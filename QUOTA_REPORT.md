# 自然语言触发 × 双端额度实测（2026-11-29 08:06–08:13）

环境：`D:\dsh\harness`，`agy` 插件 `harness` 已启用，模式 `real`，Gemini 走 `cooper.py`（纯 Python，不依赖 CDP DOM 注入）。原始 ndjson 与 sidecar 均在 `harness_workspace\nl_quota\`。

## 1. 触发测试（agy -p，不带斜杠）

四个测试都是同一句小任务的不同措辞，工作目录 `harness_workspace\nl_quota`。

| # | 措辞 | 是否自己触发 harness | Gemini 调用 | harness 耗时 | 端到端耗时 |
|---|---|---|---|---|---|
| A | 用 harness 跑一下：在当前目录建 test_trigger_a.txt 写 ok，然后读回来确认。 | **是** | 2 次 | 77.9s | 117.4s |
| B | 让 Gemini 先规划、Antigravity 本地执行，在当前目录建 test_trigger_b.txt 写 ok 再读回来。 | **是** | 3 次 | 73.1s | 99.2s |
| C | 帮我拆一下这个任务：先在线规划，再本地动手——在当前目录建 test_trigger_c.txt 写 ok 然后读回来。 | **是** | 3 次 | 75.9s | 101.2s |
| D | 在当前目录建个 test_trigger_d.txt 写 ok 然后读回来。 | **否**（直接自己做） | 0 次 | — | 13.5s |

真实输出摘录：

**A（触发）**
```text
已启动 `harness` 编排器（`--mode real`，`run_id=unified_real_20261129_080709`），正在等待其执行完成。
...
[ROUTE PLAN]
  summary: 该请求涉及在本机创建文件、写入内容并读取校验，属于纯本地文件操作，全部路由至 offline 执行。
  online (0):
  offline (1):
    - f1 cwd=D:\dsh\harness\harness_workspace\nl_quota
...
[DONE] status=completed elapsed=77.9s
```

**B（触发，且多拆了一个 online + 一个 offline）**
```text
[ROUTE PLAN]
  summary: 先由 Gemini 在线制定执行计划，再交由 Antigravity 在当前工作目录顺序执行创建文件、写入 ok 与读取验证。
  online (1):
    - o1 [gemini] 制定在工作区 ... 创建 test_trigger_b.txt、写入内容 ok 并回读验证的执行计划。
  offline (2):
    - f1 ... 创建文件 test_trigger_b.txt 并写入内容 ok
    - f2 ... 读取当前目录下的 test_trigger_b.txt 并输出其内容
[DONE] status=completed elapsed=73.1s
```

**C（触发，多拆了一个 online）**
```text
[ROUTE PLAN]
  summary: 任务包含线上规划与本地文件读写两部分，因此将步骤规划分配给 online，将创建、写入并回读 ... 分配给 offline 执行。
  online (1):
    - o1 [gemini] 简要规划在本地工作区创建 test_trigger_c.txt、写入内容 ok 并回读验证的执行步骤与检查点。
  offline (1):
...
[DONE] status=completed elapsed=75.9s
```

**D（未触发，反证）**
```text
已在当前目录创建 [test_trigger_d.txt](file:///D:/dsh/harness/harness_workspace/nl_quota/test_trigger_d.txt) 并写入 `ok`，读回内容如下：
```text
ok
```
```
输出里没有 `[ROUTE PLAN]`、没有 `[DONE]`、没有编排器启动语。

结论：**3/3 带“harness / 先规划再落地 / 拆任务”语义的措辞都自动触发了**；纯本地小任务没有误触发。

## 2. Gemini 侧：拿不到 token 数（已实测确认）

`cooper.py ask` 的返回值键（实测）：

```text
RESULT_KEYS ['answer', 'attempts', 'auth_refresh', 'bytes', 'conv', 'elapsed',
             'first_frame', 'frames', 'mode', 'model', 'retry_errors', 'rid',
             'steps', 'stream_err', 'wall_elapsed']
```

没有 `usage` / `token` 字段。对一次真实请求抓了原始流（`raw.bin`，16,783 字节，9 frames）：

```text
COUNT b'usage' 0
COUNT b'Usage' 0
COUNT b'token' 0
COUNT b'Token' 0
COUNT b'usageMetadata' 0
USAGE_CONTEXT NOT FOUND
```

也就是说，geminiweb 这条流里**根本没有** usage/token 字段，cooper 想转也转不出来。适配器落盘的 sidecar 也只有字符数：

```json
{"job_id":"gemini_web_808e9b0b42","prompt_chars":1054,"answer_chars":398,"elapsed_sec":33.7}
```

**Gemini 侧只能用“可见字符数”做代理**，不包含网页端注入的 system prompt / 工具定义，所以是下限，不是真实计费 token。

每次 harness 运行的 Gemini 调用次数（从 `orchestration_report.json` 的 nodes 实测）：

| # | route_plan | online 节点 | final_summary | 合计 |
|---|---|---|---|---|
| A | 1 | 0 | 1 | **2 次** |
| B | 1 | 1 | 1 | **3 次** |
| C | 1 | 1 | 1 | **3 次** |

“规划 1 次 + 汇总 1 次 = 2 次”只在规划器判定为**纯本地任务**时成立；措辞里带“先在线规划/让 Gemini 先规划”会诱导规划器硬塞一个 online 节点（B 的 o1 prompt 只有 146 字符，产出 825 字符，基本是把计划复述一遍），多烧一次 Gemini 调用。

可见字符数（prompt / answer）：

| # | 调用明细（role: prompt/answer chars, 秒） | 合计 chars | 粗估 tokens* |
|---|---|---|---|
| A | route 1054/398 33.7s；summary 964/652 23.5s | 2018 / 1050 | 1.5k–2.0k |
| B | route 1081/708 14.2s；online 146/825 18.1s；summary 2562/821 27.4s | 3789 / 2354 | 3.1k–4.1k |
| C | route 1075/556 23.2s；online 110/527 14.6s；summary 1959/896 28.0s | 3144 / 1979 | 2.6k–3.4k |

\* 按混合中英 1.5–2 字符/token 粗估，仅用于量级比较。

## 3. agy 侧：token 数拿得到，实测

`agy --output-format stream-json` 的 `result` 事件带完整 usage（实测原样），`--output-format json` 也直接带 usage（实测下面这条，prompt 只有“只回复 OK”，2.49 秒）：

```json
{"conversation_id":"4637f38e-...","status":"SUCCESS","response":"OK\n",
 "duration_seconds":2.4858342,"num_turns":1,
 "usage":{"input_tokens":14945,"output_tokens":31,"thinking_tokens":26,
          "cache_read_tokens":0,"total_tokens":14976}}
```

注意这条：一个 2.5 秒的极简直答也要 **14,945 输入 token**，说明 agy 每次会话本身有 ~15k 的固定上下文底座；D 的 19,875 tokens 大部分就是这个底座。

stream-json 版本：

```json
"usage":{"input_tokens":29847,"output_tokens":5343,"thinking_tokens":3748,
         "cache_read_tokens":93786,"total_tokens":35190}
```

这是**触发 harness 的外层 agy 会话**（读 skill、起子进程、等结果、写总结）的消耗。harness 内部还会再起 1–2 个 agy 子进程干本地活，那是另一笔。用 A 的 `offline_f1_input.json` 原文单独跑一次同样的本地任务，实测：

```json
{"duration":15.0,
 "usage":{"input_tokens":22292,"output_tokens":942,"thinking_tokens":530,
          "cache_read_tokens":40406,"total_tokens":23234}}
```

（这次单跑没有触发 harness，输出是直接完成，可视为一个 inner worker 的干净样本。）

汇总：

| # | 外层 agy tokens | 内层 agy 次数 | 内层 agy tokens | agy 合计 tokens | 含 cache_read |
|---|---|---|---|---|---|
| A | 35,190 | 1 | 23,234（实测） | **58,424** | 93,786 |
| B | 26,944 | 2 | ~46,468（同类估算） | **~73,412** | 46,216 |
| C | 27,422 | 1 | 23,234（同类估算） | **~50,656** | 46,572 |
| D（未触发） | 19,875 | 0 | 0 | **19,875** | 26,123 |

## 4. 两边对比

一次典型任务（A，纯本地建文件+读回）：

- Gemini：**2 次调用**，可见 prompt 2,018 字符 / answer 1,050 字符，粗估 **1.5k–2.0k tokens**；真实 token 拿不到。
- agy：**2 个进程**（外层触发 1 + 内层执行 1），合计 **58,424 tokens**（外层 35,190 + 内层 23,234）；cache_read 另有 134,192。
- 可见 token 比 ≈ **29–38 : 1（agy : Gemini）**；请求次数比 = **2 : 2 = 1 : 1**。

B/C 因为多拆了 online/offline 节点：

- B：agy ~73,412 vs Gemini 3.1k–4.1k ≈ **18–24 : 1**，请求 3 : 3。
- C：agy ~50,656 vs Gemini 2.6k–3.4k ≈ **15–20 : 1**，请求 3 : 2。

**必须说清楚的边界：**

1. 这个比值是“**agy 实测 token : Gemini 可见字符估算**”，不是同一把尺子。Gemini 网页端注入的系统提示与工具定义不在这 2k 字符里，真实 Gemini 输入 token 会更大，比值会往下走；具体大多少，拿不到。
2. “额度”不是 token。Gemini 网页版按消息/模型限额计，Antigravity 按模型请求/credits 计，两者没有公开换算率。所以**不存在一个可验证的“额度损失比”**，只能给请求次数和 token 代理值。
3. agy 的 `cache_read_tokens` 是缓存命中，通常不计入新输入；`total_tokens` 是 input+output，不含 cache_read。
4. 即使不触发 harness（D），一次 agy 直答也要 ~19.9k 输入 token；触发 harness 后外层只多 ~8k–15k，真正的大头是“内层再跑一个完整 agy 会话”。

## 5. 耗时

| # | 端到端 wall | agy 自报 duration | harness elapsed | 外层开销 |
|---|---|---|---|---|
| A | 117.4s | 112.8s | 77.9s | 34.9s |
| B | 99.2s | 95.0s | 73.1s | 22.0s |
| C | 101.2s | 96.4s | 75.8s | 20.6s |
| D | 13.5s | 8.8s | — | — |
| inner 单跑 | ~15s | 15.0s | — | — |

外层开销 = 加载 skill、拼 PowerShell、等子进程、把结果重新组织成最终回复；20–35 秒，和 harness 本身耗时同量级。

## 6. 省额度建议（基于以上实测）

1. 纯本地小任务不要带“先规划/先在线查”字样，否则规划器会加一个无用的 online Gemini 节点（B/C 各多 1 次调用）。
2. 想只跑 1 个 agy 内层进程，就在请求里明确“一个任务里完成创建+写入+读回”，否则 B 被拆成 create / verify 两个 offline 节点，agy 消耗直接翻倍。
3. 触发词用“用 harness 跑一下”比“让 Gemini 先规划、Antigravity 执行”更省：A 是 2 Gemini + 1 内层，B 是 3 Gemini + 2 内层。
