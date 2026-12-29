# 变更日志

## v0.2.0 — 2026-12-29

### 新增
- **Anthropic `/v1/messages` 兼容层**：支持非流式与完整 SSE 事件流（`message_start` → `content_block_start` → `content_block_delta` → `content_block_stop` → `message_delta` → `message_stop`）；支持 `system`（字符串/块数组）、text 内容块、`temperature/top_p/max_tokens/stop_sequences`；`stop_reason` 映射（stop→end_turn、length→max_tokens）；鉴权同时接受 `x-api-key` 与 `Authorization: Bearer`。`tools` 暂不支持（返回 400）。
- **响应缓存**：`core/cache.py` 的 `TTLCache`（LRU+TTL）+ `make_cache_key`（忽略 stream/stream_options，按语义字段计算）。命中时响应头带 `X-RevGate-Cache: hit`；流式请求命中缓存会按原协议重放 SSE；命中不写请求日志、不计入配额消耗。可通过 `cache.enabled=false` 关闭。
- **Key 级配额与限速**：`api_keys.quota_tokens` / `used_tokens` / `rpm_limit`。超配额返回 429（OpenAI：`insufficient_quota / quota_exceeded`；Anthropic：`rate_limit_error`）；RPM 用进程内 60 秒滑动窗口，超限 429 `rate_limit_error / rate_limit_exceeded`。限额检查在缓存查找之前执行。
- **渠道并发上限**：`channels.max_concurrency`（0=不限）。并发已满的候选渠道会被跳过，全部候选都满时返回 503 `channels_busy`；流式/异常路径都能正确释放计数。
- **首 token 超时切换**：`gateway.first_token_timeout`（默认 30s，0=关闭）。在首个 Delta 之前用 `asyncio.wait_for` 限时，超时即判该渠道失败并切换下一候选，`last_error` 记「首 token 超时」。
- **平滑加权轮询**：`channels.weight`，同优先级组内用 Nginx smooth WRR 选首选，组内其余渠道仍作为 failover 后备。
- **用量统计**：`request_logs` 新增 `prompt_tokens / completion_tokens / total_tokens`；新增 `GET /admin/api/stats/usage?days=N`（按日/按 Key/按渠道聚合）；`/overview` 增加 `tokens_total`、`tokens_today`。
- **Alembic 迁移**：`packages/revgate-core/src/revgate_core/migrations/`（env.py 支持异步驱动、`render_as_batch=True`），基线迁移 `0001_baseline` 含全部新字段；`Database.init()` 改为 `alembic upgrade head`；根目录提供 `alembic.ini`（`uv run alembic ...`）。
- **Postgres 预留**：`revgate-core[postgres]` 可选依赖（asyncpg），改 `database.url` 即可；未在真实 PG 上验证（**未验证**）。
- **适配器热重载**：`POST /admin/api/adapters/reload`（和管理台「重载适配器」按钮），重载所有已注册适配器所在模块 + `config.plugins`；注册表在重载期间允许同名覆盖。
- **管理台升级**：渠道表单新增权重/并发上限，列表展示权重/并发；令牌表单支持配额与 RPM，列表展示已用/配额；概览新增今日/累计 tokens 与 7 天用量/按 Key/按渠道聚合表；日志新增 tokens 列；新增「重载适配器」按钮。

### 变更
- `Balancer.candidates` 从轮询改为平滑加权轮询（权重全为 1 时行为与原来的轮流一致）。
- `GatewayService._write_log` 增加 usage 入参，同时累加 `api_keys.used_tokens`。
- 版本号统一升至 `0.2.0`。
- 新增配置节 `gateway`、`cache`（`config.example.yaml` 已同步）。

### 测试
- 测试数 25 → 44：新增 Anthropic 协议（非流式/流式/tools 拒绝/错误形态）、缓存（命中/流式重放/可关闭/key 忽略 stream）、配额与 RPM、渠道并发上限（并发双请求 + 释放后回归）、首 token 超时切换、用量统计与 overview tokens、权重字段与平滑 WRR 序列、热重载、TTL 缓存过期/淘汰/指纹稳定性。

### 已知限制
- `tools / tool_calls`、Anthropic `thinking` 块尚未实现（v0.3）。
- RPM 窗口与并发计数是单进程内存态：多副本部署不共享（v0.4 解决）。
- 渠道凭据在 sqlite 中是明文（v0.5 计划加密）。
- 未在 Postgres、Docker 真实环境验证（**未验证**）。
- v0.1 用 `create_all` 建的库没有 `alembic_version` 表，v0.2 启动时迁移会建同名的表但不会改老表结构 → 直接删掉旧的 `data/revgate.db` 重建。

## v0.1.0 — 2026-12-29

- 首个版本：OpenAI 兼容 `/v1/chat/completions`（流式/非流式）+ `/v1/models`；渠道/API Key/请求日志；优先级主备 + 同优先级轮询；首个 Delta 前失败切换；心跳巡检与自动摘除；单文件管理台；内置 `openai-compat`、`web-session`（模板）、`mock-echo` 适配器；Dockerfile / docker-compose；25 个测试。