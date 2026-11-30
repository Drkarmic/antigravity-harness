# Antigravity 本地额度查询（零 token）实现报告

日期：2026-11-30
目标：把 `harness.usage` 从“Chrome CDP 抓 Gemini 网页”改为“读取 Antigravity 本地登录凭据，直连额度接口”，查询过程不发送任何模型对话请求。

## 1. 认证链路（已实测）

1. Antigravity 桌面端把登录凭据存放在 Windows 凭据管理器：
   - Target：`gemini:antigravity`
   - Type：Generic
   - Blob：UTF-8 JSON，含 `token.access_token`、`token.refresh_token`、`token.expiry`、`id_token_email`
2. `language_server.exe` 以 `--read_host_bridge_token_from_stdin` 启动，内部已有有效登录态；日志显示
   `https://daily-cloudcode-pa.googleapis.com/v1internal:loadCodeAssist` 与
   `.../v1internal:fetchAvailableModels` 均走同一 Cloud Code endpoint。
3. 实测凭据中的 access token 已过期（expiry 为 2026-11-29T09:45:18-08:00），但 refresh token 仍有效。
   用 Antigravity 安装包内的 OAuth 客户端到 `https://oauth2.googleapis.com/token` 刷新成功。
4. 刷新后的 Bearer token 调用
   `https://daily-cloudcode-pa.googleapis.com/v1internal:retrieveUserQuotaSummary` 返回 200，
   内容与 Antigravity 的 **View Usage** 面板一致：
   - `groups[].displayName`：`Gemini Models`、`Claude and GPT models`
   - `groups[].buckets[]`：`weekly` / `5h`，字段 `remainingFraction`、`resetTime`、`disabled`、`description`

### 为什么主路径不是 `fetchAvailableModels`

`fetchAvailableModels` 确实返回每个模型的 `quotaInfo.remainingFraction` / `resetTime`，但没有 5 小时额度桶，
且第三方模型（Claude/GPT）常常只有 `resetTime`、没有 `remainingFraction`。面板上的
“Gemini Models 13% left / 5h limit 100% left”来自 `retrieveUserQuotaSummary`，所以：

- 主路径：`retrieveUserQuotaSummary`
- 降级 1：`retrieveUserQuota`（逐模型 weekly 桶）
- 降级 2：`fetchAvailableModels`（逐模型 `quotaInfo`，缺失 `remainingFraction` 按 0% 处理）

## 2. 改动文件

| 文件 | 改动 |
| --- | --- |
| `harness/antigravity_usage.py` | 新增。Windows Credential Manager 读取、OAuth 刷新、三个额度接口、解析、格式化、脱敏 |
| `harness/usage.py` | 默认 `--source antigravity`；保留 `--source gemini` / `all` 旧 CDP 路径；`--endpoint` / `--credential-target` 调试参数 |
| `harness/orchestrator.py` | `--usage` 帮助文字改为 Antigravity 本地额度 |
| `tests/test_antigravity_usage.py` | 新增。解析、格式化、凭据脱敏、两条降级路径的单测 |
| `antigravity-plugin/skills/usage/SKILL.md` | 改为零 token 本地凭据查询，更新输出契约/失败处理 |
| `antigravity-plugin/skills/harness/SKILL.md` | 额度问题说明改为“本地只读额度接口，零模型调用” |
| `antigravity-plugin/plugin.json` | 1.2.0 → 1.3.0；描述改为 Antigravity 本地额度、零 token；加 `zero-token` 关键词 |
| `antigravity-plugin/README.md` | 更新 usage 用法、旧 CDP 显式回退、输出契约 |

## 3. 真实运行结果

命令：

```powershell
$env:PYTHONIOENCODING = 'utf-8'
Push-Location 'D:\dsh\harness'
python -m harness.usage
Pop-Location
```

2026-11-30 09:46:57 UTC 的真实输出：

```text
Antigravity 用量（本地凭据直连，零模型对话）
  账户：mi***@gmail.com
  查询时间：2026-11-30 09:46:57 UTC
  Gemini Models：13% left / resets in 3d 1h；5h limit 100% left / resets in 5h
    Weekly Limit Remaining（weekly）：剩余 13%（13.26%） / 已用 87% / 重置：2026-12-03 11:18:41 UTC（3天1小时后）
    Five Hour Limit Remaining（5h）：剩余 100% / 已用 0% / 重置：2026-11-30 14:46:58 UTC（5小时后）
    Models within this group: Gemini 3.8 Flash
    Weekly Limit Remaining 说明：You have used some of your weekly limit, it will fully refresh in 3 days, 1 hour.
  Claude and GPT Models：0% left / resets in 3d 2h；5h limit 100% left / resets in 5h (disabled)
    Weekly Limit Remaining（weekly）：剩余 0% / 已用 100% / 重置：2026-12-03 12:22:13 UTC（3天2小时后）
    Five Hour Limit Remaining（5h）：剩余 100% / 已用 0% / 重置：2026-11-30 14:46:58 UTC（5小时后） / disabled（当前不适用）
    Models within this group: Claude Sonnet 4.6, Claude Opus 4.6, GPT-OSS 120B
    Weekly Limit Remaining 说明：You have hit your weekly limit, it refreshes in 3 days, 2 hours. If on a supported paid plan, you can use AI credits in the interim or upgrade to a higher tier.
    Five Hour Limit Remaining 说明：You have hit your weekly limit, the 5-hour limit does not currently apply. Your weekly limit will fully refresh in 3 days, 2 hours.
  数据来源：https://daily-cloudcode-pa.googleapis.com/v1internal:retrieveUserQuotaSummary（Antigravity 本地登录凭据）
  说明：数据来自 Antigravity 本地登录凭据，只读额度接口，未发起任何模型对话。
```

退出码 0，耗时约 3.7s。`--json` 输出同样不含任何 token/secret。

## 4. 安全边界

- 只调用 OAuth token 端点与三个额度读取接口；代码中没有 `generateContent` / `streamGenerateContent` / `countTokens` 的调用。
- access token、refresh token、OAuth client secret 不进入 stdout、JSON、异常消息或日志。
- `AntigravityCredential` 的 token 字段 `repr=False`；错误消息统一过 `redact_secrets()`。
- `--json` 只包含模型组、百分比、重置时间、说明，不含凭据。
- 不使用 Chrome，不依赖 CDP `:9222`，不打开网页。

## 5. 已知边界

- 当前实现只支持 Windows Credential Manager；macOS/Linux 需要另找凭据存储位置。
- OAuth client id/secret 来自 Antigravity 安装包里的 Gemini CLI 客户端；可用环境变量
  `ANTIGRAVITY_OAUTH_CLIENT_ID` / `ANTIGRAVITY_OAUTH_CLIENT_SECRET` 覆盖。
- 如果 Google 改了 `retrieveUserQuotaSummary` 的字段名或撤销 refresh token，命令会退出 1 并打印具体卡点，不会编造数字。
- 旧 Chrome CDP 路径仍可用 `python -m harness.usage --source gemini` 显式调用。
