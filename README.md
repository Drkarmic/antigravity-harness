# Antigravity Harness

Antigravity 的本地插件与工具集，主要包含 harness 运行时、插件定义与测试。

## 当前重点：零 Token 用量查询

`python -m harness.usage` 不再依赖给模型发对话，而是读取 Windows 凭据管理器里
Antigravity 的登录凭据，直连额度接口查询：

- `v1internal:retrieveUserQuotaSummary`（优先，含 weekly / 5h 两个 bucket）
- `v1internal:retrieveUserQuota`
- `v1internal:fetchAvailableModels`（兜底）

输出为 Gemini Models / Claude and GPT Models 两组的剩余百分比与重置倒计时，
与 Antigravity 界面里的 View Usage 面板同源。

```bash
python -m harness.usage          # 默认：本地凭据，零模型对话
python -m harness.usage --json   # 结构化输出
python -m harness.usage --source gemini   # 旧路径：通过 Chrome CDP 抓页面
```

## 目录

- `harness/` 运行时代码，`harness/antigravity_usage.py` 为额度查询实现
- `antigravity-plugin/` 插件定义（plugin.json 与 skills）
- `tests/` 测试
- `tools/`、`examples/`、`configs/` 辅助脚本与配置

## 测试

```bash
python -m pytest tests -q
```

## 说明

额度查询只读，不发起任何模型对话请求；token 不会写入输出或日志。
当前实现依赖 Windows 凭据管理器，仅支持 Windows。
