# AI 叙事层

`tools/summarize.py` 用大模型把 `data/arch-notes.json` 的紧凑语料提炼成站点叙事，产出草稿供人工校订。它只负责 `content/narrative.json` 的 `phases` 与 `regions` 两节；`site` 与 `glossary` 不属于总结对象，原样透传。数据流水线与字段契约见 [pipeline.md](pipeline.md)。

## 生成单元与语料

一个 AI 调用 = 一个 narrative 条目，按角色分工为两类任务：

- **阶段（角色：月度演进撰稿人）**：输入为当月决策清单（日期、slug、状态、中文标题、问题背景 `zh.p` 摘录）加该阶段现状文案，输出改写后的 `name`/`lead`/`points`/`note`/`items`。`lead` 用一句话概括当月主线，`points` 用 3-4 个带小标题的独立分点拆解改动方向；不写流水账。
- **区域（角色：子系统导览撰稿人）**：输入为该区域现状文案加候选清单（现状精选与高引用条目附问题背景摘录，其余仅标题以控制上下文长度），输出 `lead`/`points`/`items`。`lead` 说明子系统职责与存在必要性，`points` 拆解核心机制或分工，不按月份复述。

按条目切分的动机：输出单元与数据结构一一对应；一段失败只损失一段（重试耗尽后回退现状，新阶段本次跳过，并在报告标注）。

提示词与代码分离，全部存放在 `content/ai-prompts.json`（JSON 格式，CI 用标准库即可读取；不进站点构建产物），`summarize.py` 内不保留提示词字符串或兜底副本。改提示词只需编辑该文件后重跑脚本，无需改 Python 代码；试验新提示词可用环境变量 `AI_PROMPTS_FILE=<路径>` 指向另一份配置而不改仓库文件。

配置文件结构（`system_prompt`/`common_rules`/`instruction` 支持单个字符串或按行字符串数组，数组会按换行拼接）：

| 字段 | 作用位置 | 内容 |
| --- | --- | --- |
| `system_prompt` | system 消息 | 统一读者画像（懂编程与 AI 应用基础、未读源码的外部技术读者）、两类角色的职责边界（各管什么、不管什么、事实只能取自素材）、文本组织结构（先 lead 后 points、一个点只讲一个因果单元）、风格硬约束（具体因果优先，禁用比喻与黑话）以及对照示例。不从现有 `narrative.json` 抽取 few-shot，避免旧文案术语腔回灌 |
| `common_rules` | user 消息前半段 | 两类任务共用的字数、points 结构、slug、gloss、名称沿用等硬约束 |
| `tasks.phase.instruction` / `tasks.region.instruction` | user 消息任务声明 | 各角色的任务焦点与输出字段要求 |
| `tasks.<kind>.example_json` | user 消息末尾 | 输出 JSON 结构示例（直接写 JSON 对象，代码序列化后拼进提示词） |

代码在首次调用接口时加载并校验上述字段，缺失或类型错误直接报错退出，不会静默回退到旧提示词。不调用模型的模式（`--check`/`--apply`/`--merge-new`）不读取提示词配置。
3. **对账软约束**：slug 必须逐字来自清单；gloss 为不超过 40 字的完整解释句（说明解决什么问题，不缩写标题）；`lead` 建议 45-75 字，`points` 为 3-4 条（`label` 4-8 字、`text` 50-85 字且只讲一件事）；不出现篇数与百分比数字；已有阶段与区域名称原样沿用（名称是站点信息架构的一部分）。

## 模式与闸门

```sh
python3 tools/summarize.py              # 调 AI 重新生成 content/narrative.draft.json（已对账）
python3 tools/summarize.py --check      # 不调 AI：对现有草稿跑对账与格式化报告
python3 tools/summarize.py --apply      # 不调 AI：把已评审的草稿写入 narrative.json（保留 .bak）
python3 tools/summarize.py --merge-new  # 只合入数据中新增的阶段（CI 用）
```

人工闸门是分层的：**数据中出现全新月份**（尚无叙事的阶段）可自动合入——新月份没有会被覆盖的人写内容；**已有月份/区域的改写必须人工评审后 `--apply`**。草稿文件不入库（`.gitignore`），评审产物落盘在 `content/narrative.draft.json`。

`--check` 的对账在草稿层做两件事：slug 对账（剔除清单外 slug、迁移错月、去重）与格式化（剥 markdown 残留、零宽字符、规范破折号）。超限项（gloss 超 40 字、lead 或 points 长度偏离建议区间、points 非 3-4 条等）以软警告报告，不静默修改。运行时账簿页还有一层二次降级：`items` 里的 slug 若在数据中不存在则渲染时跳过。前端对旧格式（仅含 `para`/`desc` 的阶段或区域）自动回退显示原段落。

## 并发模型

阶段与区域任务彼此独立：读的都是只读输入（提取数据、该段现状、风格基准），写的目标互不相交。因此全部段任务交给 `ThreadPoolExecutor` 扇出，墙钟时间从「各段之和」降为「约一波次之和」（默认 4 路）。设计过程与备选方案的取舍见 [decisions/2026-11-01-ai-并发与超时.md](decisions/2026-11-01-ai-并发与超时.md)。

要点：

- **并发度是配额礼貌值**：`DEEPSEEK_PARALLEL`（默认 4）不是性能极限，而是避免对共享配额打出脉冲导致限流；配额充裕可调高。
- **顺序与完成顺序解耦**：任务返回值而非改共享状态，主线程按提交顺序收集、按 `ordered_keys` 与区域顺序重新拼装，草稿的段落顺序永远稳定，人工 diff 只见内容差异。
- **对账单点化**：`normalize_draft` 在全部结果汇聚后跑一次，并发只发生在调 AI 一步，保证收敛逻辑在一处。

## 接口与配置

调用 DeepSeek 官方 OpenAI 兼容接口 `https://api.deepseek.com/chat/completions`（默认模型 `deepseek-flash`），结构化输出用 `response_format: json_object`（messages 含 "JSON" 字样并附输出结构示例；不设 max_tokens 防截断；如接口不支持 `response_format` 则自动降级为普通 JSON 输出调用，降级调用同样享有重试保护）。直连官方接口，不依赖本地守护进程或私有配置文件。

稳定性策略：

- **自动重试**：连接失败、网络超时、HTTP 408/409/429/5xx 以及响应体非合法 JSON 时自动重试，采用指数退避加随机抖动（429 响应带 `Retry-After` 时优先按其秒数等待）。401 鉴权失败、402 余额不足与 400 参数错误等非重试性 HTTP 错误原样抛出，交由单任务兜底处理。
- **响应校验**：DeepSeek 官方 JSON 模式下模型异常输出可能被替换为纯空格，脚本对空内容（含纯空格）或 JSON 结构不符（缺 `choices`、非对象、缺 `items` 列表等）视为该次调用失败，先重试，耗尽后走任务级降级。
- **单任务隔离**：每个阶段/区域任务独立捕获全部异常——已有月份与区域回退现状，尚无叙事的新月份本次跳过；无论多少段失败，草稿文件都会落盘且脚本正常退出，不会阻断 CI 后续的数据同步与站点发布。

| 配置项 | 来源（按优先级） |
| --- | --- |
| 端点 | `DEEPSEEK_BASE_URL`（默认 `https://api.deepseek.com`）+ `/chat/completions` |
| 模型 | `DEEPSEEK_MODEL`（默认 `deepseek-flash`） |
| 超时 | `DEEPSEEK_TIMEOUT`（默认 180 秒） |
| 并发 | `DEEPSEEK_PARALLEL`（默认 4） |
| 重试 | `DEEPSEEK_MAX_RETRIES`（默认 3 次额外重试）；`DEEPSEEK_RETRY_DELAY`（退避基数秒数，默认 5，指数递增且上限 60 秒） |
| 密钥 | 仅认 `DEEPSEEK_API_KEY` 环境变量（CI 由 `secrets.DEEPSEEK_API_KEY` 注入） |
