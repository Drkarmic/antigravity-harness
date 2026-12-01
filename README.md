# Antigravity Harness

给 Google Antigravity 用的本地插件 + Python 工具，主要做两件事：

1. **查额度，不花额度**：直接读 Antigravity 的本地登录凭据去问额度接口，看到的数字和 Antigravity 里 **View Usage** 面板一样（Gemini / Claude+GPT 两组，每组有「每周」和「5 小时」两个额度）。全程不和模型对话，所以不消耗 token。
2. **线上规划，本地执行**：一句话需求进来，先让网页版 Gemini 调研、拆任务，再让本地的 Antigravity CLI（`agy`）去改文件、跑命令，最后汇总成一份报告。

装成 Antigravity 插件后，直接用中文说「看下额度」或「让 Gemini 先规划，本地执行」就会自动触发。

> 目前只支持 **Windows**：额度查询要读 Windows 凭据管理器。

---

## 快速开始

### 1. 安装

```powershell
git clone https://github.com/Drkarmic/antigravity-harness.git
cd antigravity-harness
pip install -e .
```

必须用 `-e`（可编辑安装）：插件会在任何目录下调用 `python -m harness.xxx`，而配置文件和运行记录都放在仓库目录里。

### 2. 装插件

```powershell
agy plugin install .\antigravity-plugin
agy plugin list
```

如果提示 `Access is denied`（Antigravity 桌面端正开着、占着旧版本的插件目录），先卸载再装：

```powershell
agy plugin uninstall harness
agy plugin install .\antigravity-plugin
```

### 3. 配置 OAuth 客户端（查额度需要）

额度查询需要用 Antigravity 自己的 OAuth 客户端 ID 和 secret 刷新登录令牌。仓库里**不放**这两个值，二选一提供：

**方式 A：环境变量**

```powershell
setx ANTIGRAVITY_OAUTH_CLIENT_ID "<client id>"
setx ANTIGRAVITY_OAUTH_CLIENT_SECRET "<client secret>"
```

**方式 B：本地文件** `harness/oauth_client.local.json`（已在 `.gitignore` 里，不会被提交）

```json
{
  "oauth_client_id": "<client id>",
  "oauth_client_secret": "<client secret>"
}
```

另外，Antigravity 桌面端要先登录一次，凭据才会存进 Windows 凭据管理器（条目名 `gemini:antigravity`）。

---

## 用法

### 查额度

在 Antigravity 里直接说：「看下额度」「还剩多少」「Claude 还剩多少」「超了吗」……

或者在命令行里运行：

```powershell
python -m harness.usage            # 人看的格式
python -m harness.usage --json     # JSON，方便脚本处理
harness-usage                      # 同上，pip 装好后就有这个命令
```

输出示例（数字仅为示意）：

```text
Antigravity 用量（本地凭据直连，零模型对话）
  Gemini Models：13% left / resets in 3d 1h；5h limit 100% left / resets in 4h 55m
  Claude and GPT Models：0% left / resets in 3d 2h；5h limit 100% left / resets in 4h 55m (disabled)
  ...
```

- `disabled` 表示 5 小时额度当前不生效，只看每周额度。
- 查询失败时退出码为 1，并打印具体原因，不会编造数字。

### 线上规划 + 本地执行

在 Antigravity 里说：「让 Gemini 先规划一下，需要改文件的交给本地执行」「线上线下的活分开干」，或者用 `/harness <需求>`。

命令行：

```powershell
# 先用 mock 模式检查链路是否通（不调用真实模型，也不改文件）
python -m harness.orchestrator --mode mock --request "列出这个目录的文件" --workdir .

# 真实运行
python -m harness.orchestrator --mode real --request "<一句话需求>" --workdir <要改的目录>
```

**real 模式还需要：**

| 依赖 | 说明 |
| --- | --- |
| `agy` | Antigravity CLI，要在 PATH 里，或者用 `--agy-binary` 指定 |
| `cooper.py` | Gemini 网页版的 Python 客户端。**不在本仓库里**，需要自己拿到后用 `--cooper-py` 指定 |
| Chrome 调试端口 | 开着 `--remote-debugging-port=9222` 且已登录 Gemini 的 Chrome |

运行完会打印路由计划、每个任务的执行结果、Gemini 原文、最终总结，以及报告路径（在 `harness_workspace/runs/<run_id>/` 下）。

---

## 配置

默认配置是 `configs/pro_config.json`，里面没有任何个人路径。**不要直接改它**，要改就复制一份：

```powershell
copy configs\local_config.example.json configs\local_config.json
```

然后修改 `local_config.json`（已被 git 忽略）。路径支持 `~` 和 `%VAR%`，Windows 下也可以写正斜杠。

配置文件按以下顺序查找，找到第一个就用：

1. 命令行 `--config <路径>`
2. 环境变量 `HARNESS_CONFIG`
3. `configs/local_config.json`
4. `configs/pro_config.json`

几个常用项也可以直接用环境变量覆盖：

| 环境变量 | 作用 | 对应命令行参数 |
| --- | --- | --- |
| `HARNESS_CONFIG` | 配置文件路径 | `--config` |
| `HARNESS_AGY_BINARY` | `agy` 可执行文件路径 | `--agy-binary` |
| `HARNESS_COOPER_PY` | `cooper.py` 路径 | `--cooper-py` |
| `ANTIGRAVITY_OAUTH_CLIENT_ID` / `_SECRET` | 查额度用的 OAuth 客户端 | — |

---

## 常见问题

**`No module named harness`**
还没在当前 Python 环境里安装。在仓库目录运行 `pip install -e .`。

**`缺少 OAuth 客户端凭据`**
见上文「配置 OAuth 客户端」。

**`读不到 Windows 凭据管理器里的 gemini:antigravity`**
打开 Antigravity 桌面端并登录，然后重试。

**`real 模式需要 cooper.py` / `找不到 cooper.py`**
`cooper.py` 不随仓库分发，需要另外获取后用 `--cooper-py` 或 `HARNESS_COOPER_PY` 指定。只想检查链路的话，用 `--mode mock`。

**`未在 PATH 中找到 Antigravity CLI`**
装好 Antigravity CLI，确认 `agy --help` 能运行；或者用 `--agy-binary` 指定完整路径。

---

## 目录结构

```text
harness/                  核心代码
  usage.py                额度查询入口（python -m harness.usage）
  antigravity_usage.py    读本地凭据、调额度接口
  orchestrator.py         编排入口（python -m harness.orchestrator）
  router.py / scheduler.py / blackboard.py   任务拆分、DAG 调度、运行记录
  adapters/               各后端适配器：Gemini 网页、agy CLI、NotebookLM、Colab
antigravity-plugin/       Antigravity 插件（plugin.json + skills）
configs/                  配置文件与示例
tests/                    单元测试
examples/ tools/          辅助脚本
*_REPORT.md 等            原作者的开发记录，可以不看
```

## 开发

```powershell
pip install -e ".[test]"
python -m pytest
```

## 安全说明

- 额度查询只调用只读的额度接口，从不调用 `generateContent`、`countTokens` 等会产生用量的接口。
- access token、refresh token 和 client secret 不会出现在输出、日志或 JSON 里。

## 许可

MIT
