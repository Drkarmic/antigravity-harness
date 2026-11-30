# 本轮报告：node 2 复用 node 1 的 conv（2026-11-29）

目标：解决上一轮唯一未达标项——**node 2 没有真正复用 node 1 的 Gemini 会话**。
结论先说：**page+conv 判死，pure+conv 打通并已接进 DAG；两次真实两节点 run 都拿到同一 conv。**

---

## 1. 决定性实验（真实输出）

探针：`D:\dsh\_probe\conv_persist_probe.py`，同一进程内三步：
pure 新建 → pure `_ask_once(conv=...)` 续聊 → page `ask(conv=...)` 续聊。

```
{"tag": "pure_new", "conv": "c_1cc2ae3e446cc471", "answer": "PURE-ONE", "mode": "pure", "elapsed": 17.6, "frames": 11, "bytes": 25506}
{"tag": "pure_conv", "target": "c_1cc2ae3e446cc471", "returned_conv": "c_1cc2ae3e446cc471", "same": true, "answer": "PURE-TWO", "elapsed": 39.9, "frames": 9, "bytes": 21568, "steps": [["attach", false], ["conv72", true], ["aid0_post", 200, "8\n[1,1,7]\n"]]}
{"tag": "page_conv", "target": "c_1cc2ae3e446cc471", "returned_conv": "c_51f7784ee1b32825", "same": false, "answer": "PAGE-THREE", "mode": "page+conv", "elapsed": 25.8, "frames": 9, "bytes": 15715, "steps": [["typed", "typed"], ["send", "clicked"], ["init_continued", "..."], ["aid0_held", 2401], ["init", "...", "..."], ["aid0_post", 200, "8\n[1,1,7]\n"]]}
{"tag": "total", "elapsed": 83.4}
```

三条事实：

1. **pure 会话不是一次性的**：同一个 `c_1cc2ae3e446cc471` 被 pure 路径续上，答案
   `PURE-TWO` 正常返回，`conv72=true`。
2. **page+conv 确实回落新会话**：目标 `c_1cc2...`，页面返回 `c_51f7...`，`same=false`。
   它不报错、照样出答案——这是最危险的静默上下文丢失。
3. 上一轮真实 run 也复现同一现象：`real_conv_01` 目标 `c_c5c12059cdfe155e`，
   node 2 实际 `c_fca5cd7cfb6e2e31`（`conv_log.jsonl` 两条不同 conv）。

> 修正此前 README 的一句话：pure 会话**在协议层可续**，只是网页 `/app/<hex>`
> 不认它（page 路径才会回落）。这两件事以前被混成了一句“pure 不持久化”。

---

## 2. 代码改动

| 文件 | 改动 |
| :--- | :--- |
| `harness/adapters/gemini_cooper.py` | 新增 `conv_mode`（默认 `pure`）：有 conv 时走 `cooper._ask_once(prompt, None, conv, timeout)`；**强制校验返回 conv == 目标 conv**，不等即抛错并自动回退到“新会话 + 内联上游产物”；metadata 记录 `conv_target/conv_reused/inline_fallback/fallback_reason/artifact_chars_saved`；header 增加对应行 |
| `configs/pro_config.json` | `gemini_web.conv_mode = "pure"` |
| `examples/run_pro_pipeline.py` | 传入 `conv_mode`；node 2 prompt 增加 `# design-recall:` 行用于证明它读到了上文；`[CONV HANDOFF]` 打印 reused/fallback/saved_chars |
| `tests/test_gemini_cooper.py` | 新增 2 项：pure 续聊同 conv 且不内联上游；conv 不匹配时回退内联并留证 |
| `README.md` | 0.5 节改为实测对照表，写清“协议可续 / 网页不可见”的边界 |

回退逻辑的意义：哪怕以后服务端改了行为，node 2 也不会在“新会话”里假装成功——
要么同 conv，要么把上游产物内联重跑，并把原因写进产物 header 和 JSON。

单测：

```
Ran 12 tests in 1.228s
OK
```

---

## 3. 真实两节点 DAG（两次）

```
[HARNESS] run_id=real_conv_03 status=completed
  - node_g1_design: done (attempts=1)
  - node_g2_impl: done (attempts=1)

[CONV HANDOFF]
  design_md__meta: conv=c_86b4cf3da2988852 mode=pure reused=False fallback=False saved_chars=0 elapsed=22.0s attempts=1
  impl_md__meta: conv=c_86b4cf3da2988852 mode=pure+conv reused=True fallback=False saved_chars=450 elapsed=28.5s attempts=1
```

```
[HARNESS] run_id=real_conv_04 status=completed
  - node_g1_design: done (attempts=1)
  - node_g2_impl: done (attempts=1)

[CONV HANDOFF]
  design_md__meta: conv=c_503ffb6bc7bc3138 mode=pure reused=False fallback=False saved_chars=0 elapsed=15.2s attempts=1
  impl_md__meta: conv=c_503ffb6bc7bc3138 mode=pure+conv reused=True fallback=False saved_chars=641 elapsed=18.7s attempts=1
```

node 2 产物 header（run 03）：

```
- conv: `c_86b4cf3da2988852`
- mode: `pure+conv`
- conv_target: `c_86b4cf3da2988852` / reused=True
- elapsed: 28.5s / attempts=1
```

**上下文确实被复用了，不只是 conv id 相同**：node 2 被要求在代码块前输出
`# design-recall:`，两次都命中 node 1 的设计内容：

```
run 03: # design-recall: 2的幂次退避加抖动与上限，瞬态异常重试、致命异常立即抛出
run 04: # design-recall: 指数退避按 2 的幂次等待，仅重试指定异常，遇非目标异常立即抛出。
```

两次产物的代码块都真实执行通过：

```
run 03: EXTRACTED 3180 chars
        STDOUT: All retry_call self-tests passed.
        EXIT: 0
run 04: EXTRACTED 4002 chars
        STDOUT: ALL SELF-TESTS PASSED
        EXIT: 0
```

---

## 4. 代价与失败率

| 方案 | 真正复用 conv | node 2 prompt | 端到端耗时 | 失败模式 | 判断 |
| :--- | :--- | :--- | :--- | :--- | :--- |
| page+conv（旧） | **0/2** | 417 字符（且没有设计内容） | 38.6s | 静默新会话，上下文丢失仍报 done | **判死**，不再作为默认 |
| pure+conv（新） | **3/3**（探针 1 + DAG 2） | 495 字符（指令 + 路径/sha 引用） | 18.7–28.5s | 返回 conv 不等或异常时自动内联回退 | **采用** |
| 新会话 + 内联（旧 fallback） | n/a（每次都新会话） | 826 字符（run 02，旧指令）/ 约 1,005–1,196 字符（当前指令 + 内联 450–641 字符设计正文） | 29.1s | 超过 12,000 字符截断，节点越多重复越大 | 保底方案，保留 |

上下文账（不夸大）：

- 本次小样本里 node 2 prompt 从“内联约 1,005–1,196 字符”降到 **495 字符**，
  省掉的是**上游正文的重复拼接**（约 450–641 字符 + 围栏/标题）。
- 上限不是 450 字符：每个上游产物最多可省 `max_artifact_chars=12000` 字符，
  且多依赖节点会线性叠加；同时避免 12,000 字符截断造成的语义丢失。
- **不等于模型总上下文变少**：上一轮对话仍留在 Gemini 服务端上下文里，
  省的是“本端 prompt 组装/传输/截断风险”，不是服务端 token 总量。
- 延迟没有变差：pure+conv 18.7–28.5s，低于 page+conv 的 38.6s，与内联的 29.1s 相当。

值不值得：**值**。理由是正确性而非省字：旧路径下 node 2 根本看不到 node 1 的设计，
却会返回一个“成功”的实现；新路径两次都证明看到了，并且有 conv 不等时的硬回退。

---

## 5. 仍然没做 / 边界

1. **回退路径只有单测，没有真实触发**：真实服务端两次都同 conv，未制造出
   “conv 不匹配”的线上场景；单测覆盖了 mismatch → 内联重跑 → metadata 留证。
2. **网页侧仍不可见**：pure 会话在 `/app/<hex>` 打开会回落新会话，因此不能靠
   “打开网页接着聊”来复用；复用必须走 `cooper._ask_once`。
3. `cooper.py` 仍在 `D:\dsh\_probe`，本轮未移动、未改它的公开 CLI；适配器直接调用
   其内部 `_ask_once`。若以后升级 cooper，需要保留该函数签名或在 adapter 里加适配层。
4. 未测多轮（3 节点以上）链路；当前只证明 2 节点同 conv 稳定。
