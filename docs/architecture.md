# 架构说明

## 1. 分层与依赖方向

```
apps/revgate-server  ──►  packages/revgate-core  ◄──  packages/revgate-adapters
   (FastAPI 路由/静态)        (领域核心，零 HTTP 框架依赖)       (内置适配器)
```

- `revgate-core` 不 import fastapi / starlette，方便以后加 CLI、worker、或换 web 框架。
- `revgate-adapters` 只依赖 `revgate-core` 的协议定义 + httpx。
- `revgate-server` 只做 HTTP 适配：把 OpenAI 报文转成 `ChatRequest`，把 `Delta` 拼回 OpenAI 响应/SSE。

## 2. 一次 chat.completions 的完整链路

1. **路由** `routes_openai.require_api_key`：取 `Authorization: Bearer` 或 `x-api-key` → sha256 → 查 `api_keys.key_hash` → 校验 enabled。
   失败返回 OpenAI 风格错误 `{"error": {"message", "type": "authentication_error", "code": "invalid_api_key"}}` + 401。
2. **报文转换** `ChatRequest.from_openai_payload`：已知字段（model/messages/stream/temperature/max_tokens）单独存，其余原样进 `extra` 透传给适配器。
3. **可用性预检** `service.ensure_model_available`：在返回 StreamingResponse 之前确认存在「enabled 且 healthy 且声明了该模型」的渠道，否则 503 + `code: no_channel`（避免 200 之后才发现无渠道）。
4. **选渠道** `Balancer.candidates(channels, model)`：
   - 过滤 `enabled and healthy and model in models`
   - 按 `(priority, id)` 升序；同 priority 的组内按请求计数轮转（round-robin）
   - 列表顺序就是尝试顺序
5. **尝试渠道** `service.chat_stream`（async generator）：
   - 实例化适配器：`config = config.yaml.adapters[type] ⊕ channel.config`
   - `async for delta in adapter.chat(req)`
   - **首个 Delta 之前**任何异常 → 记录该渠道失败（`fail_count += 1`，达到 `fail_limit` 置 `healthy = False`），写 error 日志，**继续下一个候选**（对客户端无感）
   - **首个 Delta 之后**异常 → 无法换渠道（响应已开始），写 error 日志并结束流，SSE 以 `{"error": ...}` 帧收尾
   - 正常结束 → `healthy = True, fail_count = 0, last_error = None`，写 ok 日志（含 latency_ms），`api_keys.request_count += 1`
6. **组装响应**：
   - 非流式：把 Delta 拼成 `chat.completion`（content、reasoning_content、finish_reason、usage）
   - 流式：先发 role chunk，再逐 Delta 发 `chat.completion.chunk`，最后 finish chunk（带 usage）+ `data: [DONE]`；响应头含 `X-Accel-Buffering: no`

## 3. 失败与健康状态语义

| 状态 | 含义 | 谁在改 |
|---|---|---|
| `enabled` | 管理员开关 | 仅管理 API |
| `healthy` | 运行时健康 | 热路径失败累计 / watchdog 巡检成功或失败 |
| `fail_count` | 连续失败计数 | 成功清零；失败 +1 |

- 热路径与 watchdog 共用同一个 `fail_limit`，任一来源连续失败达到阈值就摘除。
- 管理员 PATCH `{"enabled": true}` 时顺带复位 `healthy=True, fail_count=0, last_error=None`，用于手动救回被摘除的渠道。
- watchdog 是后台 asyncio 任务（FastAPI lifespan 中启动/取消），间隔 `watchdog.interval`，单个渠道 `asyncio.wait_for(..., timeout)`。

## 4. 表结构

- `channels(id, name[uniq], type, config JSON, models JSON, enabled, healthy, priority, fail_count, last_test_at, last_error, created_at, updated_at)`
- `api_keys(id, name, key_hash[uniq], key_preview, enabled, request_count, last_used_at, created_at)` —— 只存 sha256 哈希，明文只在创建时返回一次
- `request_logs(id, created_at, key_id, key_name, channel_id, channel_name, model, stream, status, latency_ms, error)`

v0.1 用 `Base.metadata.create_all` 建表；v0.3 接 Alembic 迁移（届时 `Database.init` 改为 `run_migrations`）。换 Postgres 仅需改 `database.url` 为 `postgresql+asyncpg://...` 并安装 asyncpg。

## 5. 关键设计取舍

- **适配器统一吐 `Delta` 而不是分开写 stream / non-stream**：一个实现两用；非流式只是「收集全部 Delta」。代价是非流式场景适配器仍按流式请求上游（OpenAI 兼容上游普遍支持）。
- **不做「纯网关壳」的渠道级重试计数表**：`fail_count` 直接放 channels 表，读管理台一眼能看，SQLite 单机够用。
- **管理台不做 Vue 构建链**：单文件原生 JS 调 `/admin/api`，零构建零 node 依赖；后续要体验升级再换前端不迟（API 已经是稳定的 JSON 合同）。
- **配置优先级**：`config.yaml.adapters[type]` 全局默认 < 渠道 `config` 字段；这样多账号同类型渠道只写差异字段。
- **鉴权**：API Key 用 sha256（无需加盐：key 本身 256bit 随机），管理口令用 `hmac.compare_digest` 常量时间比较。
- **不碰 AGPL**：所有代码从头写；适配器只需遵守 `Adapter` 抽象（`test` + `chat`），协议定义本身就是通用网关模式，不依赖 free-one-api 的任何实现细节。

## 6. v0.2 新增链路细节

### 请求入口顺序（OpenAI / Anthropic 一致）
1. 路由鉴权 `require_api_key`（Bearer / x-api-key → sha256 查库）
2. 协议翻译（Anthropic：`system` → 首条 system message，content 块数组展平；`stop_sequences` → `stop`）
3. **限额检查先于缓存**：`service.check_key_limits(key)` → 配额（`used_tokens >= quota_tokens`）→ 429 `quota_exceeded`；RPM（60s 滑动窗口）→ 429 `rate_limit_exceeded`。放在缓存之前，避免超限 Key 蹭缓存。
4. 缓存查找：`make_cache_key(payload)` 哈希 `model/messages/system/采样参数/其余未知字段`，忽略 `stream/stream_options`。命中 → 非流式直接返回 JSON、流式用 `_replay_stream` 按原协议重放 SSE，响应头 `X-RevGate-Cache: hit`，**不写日志、不计配额**。
5. `service.chat_stream`：候选渠道 → 过滤并发已满（`_inflight[id] >= max_concurrency`） → 逐个尝试；**首个 Delta 用 `asyncio.wait_for(..., first_token_timeout)` 限时**，超时转 `AdapterError("首 token 超时")` 计入失败并可切换下一候选；成功后写缓存（仅流正常结束/非流成功且内容非空）。
6. `_write_log`：记录 `prompt/completion/total_tokens`（来自 Delta.usage），同时 `api_keys.used_tokens += total_tokens`（仅 status=ok）。

### 渠道选择（平滑加权轮询）
同优先级组内用 Nginx smooth WRR：每次 `cur[ch] += weight`，取最大者为本次首选并 `cur[best] -= sum(weights)`。权重全 1 时等价轮询；3:1 时序列为 `A,A,B,A` 循环。组内其余渠道保持原顺序跟在首选之后作为 failover 后备。

### 并发计数
`GatewayService._inflight: dict[int, int]`，单进程 asyncio 事件循环内「检查 + 自增」之间没有 await，天然原子；在 `finally` 中自减，覆盖正常结束/异常/流中断/超时取消。多副本部署时各进程独立计数（v0.4 计划分布式化）。

### 新表字段（迁移 0001_baseline）
- `channels`: `weight`(default 1)、`max_concurrency`(default 0)
- `api_keys`: `quota_tokens`(0)、`used_tokens`(0)、`rpm_limit`(0)
- `request_logs`: `prompt_tokens`(0)、`completion_tokens`(0)、`total_tokens`(0)

### Anthropic 协议映射
| Anthropic | 内部/OpenAI |
|---|---|
| `system`（str / block[]） | 前置 `{"role":"system"}` message |
| `messages[].content` 数组 | 只取 `type=text` 块拼接；`image` → `[image]` 占位 |
| `stop_sequences` | `extra["stop"]` |
| `stop_reason` | stop→`end_turn`、length→`max_tokens`、tool_calls→`tool_use` |
| `tools/tool_choice` | v0.3：`input_schema`→`parameters`、`any→required`、`tool→{"type":"function","function":{"name"}}`（跳过服务端内置工具） |
| 流式事件 | `message_start` → 逐块 `content_block_start`/`content_block_delta`/`content_block_stop`（thinking / text / tool_use 各自成块）→ `message_delta(stop_reason, usage)` → `message_stop` |

### 热重载
`reload_adapters(extra_modules)`：收集注册表中所有类的 `__module__` + `config.plugins`，置 `_RELOADING=True` 后 `importlib.reload`（未导入的走 `import_module`），期间 `register_adapter` 允许同名覆盖新类。适配器每请求实例化，所以下一次请求即用新实现；渠道数据不受影响。

### Alembic
`Database.init()` → 线程内 `command.upgrade(cfg, "head")`（在 `asyncio.to_thread` 里跑，因为 async env.py 内部自己 `asyncio.run`）。`env.py` URL 优先级：程序设置的 `sqlalchemy.url` > 环境变量 `REVGATE_DATABASE_URL` > 默认 sqlite。全量 `render_as_batch=True`，方便 sqlite 改列。
## 7. v0.3 新增链路细节（反代 DeepSeek）

### 统一 Delta 协议
- `Delta.tool_calls` 承载 OpenAI 流式 `delta.tool_calls` 片段（`index` + `id/type/function.name/function.arguments`）。
- `merge_tool_call_fragments(acc, fragments)` 按 `index` 聚合：首个片段通常带 `id/name`，后续片段只带 `arguments` 追加；非流式整包 JSON 的 `message.tool_calls` 会被适配器转成带 `index` 的片段形态，上层走同一合并逻辑。

### OpenAI 入口
- 流式：`delta` 同时可含 `content` / `reasoning_content` / `tool_calls`；末尾 chunk 的 `finish_reason` 缺省时按 `tool_calls` 聚合结果兜底为 `tool_calls`。
- 非流式：`message.tool_calls` 为聚合结果；无正文时 `content=null`。
- 缓存：`payload.tools || payload.functions` 存在时 `cache_key=None`（跳过查/写缓存）。

### Anthropic 入口 → OpenAI 内部请求
| Anthropic 请求 | 转换 |
|---|---|
| `system` | 首条 `role:"system"` message |
| assistant `thinking` 块 | `reasoning_content`（拼接） |
| assistant `tool_use` 块 | `tool_calls[{id, type:"function", function:{name, arguments: json(input)}}]`；无正文时 `content:null` |
| assistant 有 `tool_calls` 无 thinking | 默认补 `reasoning_content: ""`（`gateway.inject_reasoning_content`），满足 DeepSeek 带 tools 的回传要求 |
| user `tool_result` 块 | 按顺序转 `role:"tool"` 消息（`tool_call_id=tool_use_id`），同消息剩余 text 合并成紧随其后的 `role:"user"` |
| `tools` | `[{type:"function", function:{name, description?, parameters: input_schema}}]`，跳过无 `input_schema` 的服务端内置工具 |
| `tool_choice` | `auto→"auto"`、`any→"required"`、`tool→{"type":"function","function":{"name"}}`、`none→"none"` |
| `thinking` | `enabled/adaptive/auto → {"type":"enabled"}`，`disabled/none → {"type":"disabled"}` |
| `output_config.effort` | `reasoning_effort`（`medium→high`，其余透传 low/high/max） |
| 带 `tools` | 跳过缓存 |

### OpenAI 上游响应 → Anthropic 响应
- 非流式：`content` 块顺序 `[thinking?, text?, tool_use...]`；`tool_use.input` 由 `function.arguments` JSON 解析得到；无正文且只有工具调用时不出空 text 块；`stop_reason`：`tool_calls→tool_use`。
- 流式 `_AnthropicStreamState`：
  - 当前块与目标类型不一致时先 `content_block_stop`（thinking 块收尾前追加一条 `signature_delta`，值为 `revgate-`+sha256 前 32 hex 的确定性签名）；
  - 新块 `content_block_start`（thinking / text / tool_use 三种，`index` 从 0 递增）；
  - `reasoning→thinking_delta`、`content→text_delta`、`tool_calls` 片段→`input_json_delta`（按 OpenAI tool `index` 映射到独立块，多工具依次开块）；
  - 结束：关闭当前块 → `message_delta(stop_reason, usage)` → `message_stop`；异常时以 `event: error` 收尾。
- 缓存重放：`_replay_stream` 复用同一个状态机把缓存文本/思考按块重放。

### deepseek 适配器
- 继承 `OpenAICompatAdapter`，只覆盖 `_base_url`（`https://api.deepseek.com` 自动补 `/v1`）、`supported_models`（默认 `deepseek-flash`/`deepseek-v4-pro`）、`_build_payload`（缺省注入 `thinking:{"type":"enabled"}` 与 `reasoning_effort:"high"`，请求显式值优先）。
- 上游 4xx/5xx 由父类抛 `AdapterError("上游 HTTP <code>: <body 前 500 字>")`，便于看到 DeepSeek 的 400 原始错误（如 reasoning_content 缺失）。


## 8. v0.4 新增链路细节（纠偏：回归「逆向适配器平台」内核）

对照 free-one-api 学习结论（`docs/free-one-api-study.md`）补齐的 4 个骨架 + 1 个真实网页渠道。

### 8.1 适配器能力声明（`revgate_core/adapter.py`）
`Adapter` 新增可覆写的能力方法（类方法或普通方法均可，选渠道时通过适配器实例读取，支持按渠道配置变化）：

| 方法 | 默认 | 作用 |
|---|---|---|
| `function_call_supported()` | `True` | 带 `tools`/`functions` 的请求只路由到声明 True 的渠道（**硬过滤**）。`mock-echo`、`web-session`、`deepseek-web` 为 False |
| `stream_mode_supported()` | `True` | 适配器是否原生流式（False 时整包返回一个 Delta，网关照样按流式下发） |
| `multi_round_supported()` | `True` | 是否支持多轮语义 |
| `supported_path()` | `/v1/chat/completions` | 对外协议路径；网关内部统一成 ChatRequest |
| `config_comment()` | 类 docstring 首段 | 管理台/详情接口展示的配置说明 |

`list_adapters()` / `GET /admin/api/adapters` / `GET /admin/api/adapters/{type}` 输出 `capabilities{function_call,stream,multi_round,supported_path}` 与 `config_comment`。

`GatewayService.chat_stream`：`needs_functions = bool(req.extra["tools"] or req.extra["functions"])` → `_channel_supports_request(channel, needs_functions)` 过滤候选；全部被过滤时 503 `no_channel`（带 tools 时错误信息注明需要 function call 支持）。

### 8.2 `channel.model_mapping`（迁移 `0002_channel_model_mapping`）
- 列：`channels.model_mapping TEXT DEFAULT '{}'`（JSON 对象：客户端模型名 → 上游模型名）。
- 渠道可接的模型名 = `models` 列表 ∪ `model_mapping` 的**键**（`channel_accepts_model`）；`/v1/models` 汇总所有 enabled+healthy 渠道的并集（`channel_model_names`）。
- 选中渠道后：`effective_model = model_mapping.get(req.model, req.model)`，用 `dataclasses.replace(req, model=...)` 生成新请求交给适配器（不改原 req，失败切换下一个渠道时各自按自己的映射改写）；**RequestLog.model 仍记客户端原始模型名**。

### 8.3 调度策略：`gateway.balance_strategy: balanced | priority`（默认 `balanced`）
- 第一排序键始终是 `priority` 分层（保持主备语义）。
- 层内 `balanced`：`key = (last_used + 5 × inflight, channel.id)` 升序。
  - `Balancer._last_used[channel_id]` 在每次开始尝试该渠道时 `mark_used()` 记为 `time.monotonic()`；从未使用 = 0；
  - `inflight` 取 `GatewayService._inflight`（同一份并发计数，服务并发上限与打分共用）；
  - 语义 = free-one-api 的 `lastUseTime − using_amount×5` 打分（越久未用 + 越闲分越高），差异是：用精确时间戳代替 5 秒量化桶、同分按 id 稳定排序（便于测试）。
- 层内 `priority`：既有 Nginx 平滑加权轮询（按 `weight`）。
- 效果：两个同优先级渠道时请求严格交替（A,B,A,B…）；主渠道 priority 更小时永远先试主渠道，失败再落到备用。

### 8.4 适配器实例缓存（会话状态得以跨请求存活）
- `GatewayService.get_adapter(channel)`：`self._adapters[channel_id] = (type, config_json, instance)`，type 或 config 变化自动重建；`build_adapter()` 仍是无缓存新建（watchdog / 管理台测试用）。
- 热重载适配器后 `POST /admin/api/adapters/reload` 调 `service.reset_adapters()` 清缓存（旧类实例与会话状态一并释放）。
- 影响：会话型适配器（`deepseek-web`）可以把 `ConversationStore` 挂在实例上；普通适配器共用实例也无状态风险（它们只读 `self.config`）。
- 仍为单进程内存态：多 worker 各自独立。

### 8.5 会话型适配器骨架（`revgate_adapters/session.py`）
- `conversation_fingerprint(messages)`：首条 user 消息的 sha1；
- `flatten_messages(messages)`：`System:/User:/Assistant:/Tool result:` 标签拼接（assistant 带 tool_calls 时附 JSON）；
- `ConversationStore.plan_turn(messages)` → `TurnPlan(reuse, prompt, record, is_new_remote_session)`：
  - `reuse=True` 条件：同指纹记录存在 + 有 `remote_session_id` + 末条是 user + **倒数第二条 assistant 正文 == 记录里的 `last_assistant`**；满足则 `prompt = 最后一条 user 文本`；
  - 否则 `reuse=False`，`prompt = flatten_messages(messages)`，分配新记录（覆盖旧槽，放弃旧远端会话）。
- `ConversationStore.commit(plan, remote_session_id=..., parent_message_id=..., assistant_text=...)`：一轮成功结束后写入记录并 LRU 更新（容量 `max_cached_sessions`，默认 8）。
- 失败处理：续用路径抛异常时 `store.drop(fingerprint)`（下次自动新建）；新建路径失败不 commit。

### 8.6 `deepseek-web` 适配器（B 通道）
- 详见 `docs/deepseek-web.md`。要点：`/api/v0/chat_session/create` → `/api/v0/chat/create_pow_challenge` → wasmtime 跑 `sha3_wasm_bg.wasm::wasm_solve`（`asyncio.to_thread`，实例带锁）→ `/api/v0/chat/completion` SSE（`ready`/`update`/`close`；`process_update` 处理 fragment 快照、`response/fragments` 追加、`response/fragments/-1/content` 增量、`accumulated_token_usage`）。
- 模型名 = 网页开关组合（`web-deepseek` / `-think` / `-search` / `-search-think` / `-pro`），请求 extra 里的 `thinking`/`search` 可覆盖。
- 能力：`function_call_supported=False`（带 tools 的请求自动走官方 API 渠道），`multi_round_supported=True`。
- `test()` 用 `chat_session/create` 探活。

### 8.7 表结构变更（0002）
- `channels` 新增 `model_mapping TEXT NOT NULL DEFAULT '{}'`（batch 模式加列，sqlite 兼容）。
