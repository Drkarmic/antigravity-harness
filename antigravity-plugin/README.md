# Harness 插件（Antigravity）

这是 **Antigravity 原生插件**（不是 Claude Code 插件）。安装、配置和命令行用法见仓库根目录的 [README](../README.md)，这里只说明插件本身。

## 包含的两个 skill

| skill | 做什么 | 什么时候触发 |
| --- | --- | --- |
| `usage` | 查当前额度，运行 `python -m harness.usage`，原样返回输出 | 「看下额度」「还剩多少」「Claude 还剩多少」「超了吗」 |
| `harness` | 让 Gemini 在线规划、本地 `agy` 执行，运行 `python -m harness.orchestrator --mode real` | 「让 Gemini 先规划，本地执行」「线上线下分开干」，或 `/harness <需求>` |

两者不会抢同一句话。问额度时**不会**启动编排器，否则会白白消耗正在查询的额度。

## 前提

插件只负责调用命令，真正干活的是 `harness` Python 包。所以要先在仓库根目录运行：

```powershell
pip install -e .
```

否则 skill 会报 `No module named harness`。

## 安装 / 管理

```powershell
agy plugin install .\antigravity-plugin
agy plugin list
agy plugin disable harness
agy plugin enable harness
agy plugin uninstall harness
```

升级时如果报 `Access is denied`，先 `uninstall` 再 `install`。

## 试一下

```powershell
agy -p "看下我现在额度还剩多少" --dangerously-skip-permissions
agy -p "/harness 在当前目录创建 proof.txt，内容为 harness-plugin-ok，然后读取验证。" --dangerously-skip-permissions
```

## 输出规则（写在 SKILL.md 里，供 Antigravity 遵守）

- **额度**：命令输出要原样贴出，不能概括成「Gemini 还剩 13%」，也不能四舍五入、翻译或合并行。
- **编排**：每个 `=== 调用 Gemini ===` 块必须逐字贴出，不能用「Gemini 说……」转述。原文同时保存在报告的 `gemini_raw_outputs[].path` 里。
- 命令失败时返回原始报错和退出码，不能编造结果。

## 目录

```text
antigravity-plugin/
  plugin.json
  assets/logo.svg
  skills/usage/SKILL.md
  skills/harness/SKILL.md
  skills/harness/references/orchestrator-internals.md   # 参考资料，不是 skill
```
