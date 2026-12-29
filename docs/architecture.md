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