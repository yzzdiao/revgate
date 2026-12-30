# 反代 DeepSeek 部署与使用指南

> 本文只讲 **A 通道（DeepSeek 官方 API）**。**B 通道（网页版逆向，主通道）** 的部署与「B 主 A 辅」双渠道统一模型名配置见 [docs/deepseek-web.md](deepseek-web.md)。

> 适用版本：RevGate v0.3.0+。目标：把 DeepSeek 官方 API 作为上游，经 RevGate 对外统一暴露 OpenAI `/v1/chat/completions` 与 Anthropic `/v1/messages` 两个入口。
> DeepSeek 官方文档要点（2026-12 核对）：OpenAI 格式 base_url 为 `https://api.deepseek.com`（`/v1` 亦可）、Anthropic 格式为 `https://api.deepseek.com/anthropic`；模型 `deepseek-flash`（1M 上下文、支持图像、价格更低）与 `deepseek-v4-pro`（1M 上下文、不支持图像）；思考模式默认开启、默认 effort=high；思考模式下 `temperature/presence_penalty/frequency_penalty` 不生效（设置了也不报错）；**请求携带 `tools` 时，历史 assistant 消息必须回传 `reasoning_content`，否则返回 400**。来源：<https://api-docs.deepseek.com/zh-cn/guides/thinking_mode/>、<https://api-docs.deepseek.com/zh-cn/quick_start/pricing/>

## 1. 为什么用 `deepseek` 适配器而不是通用 `openai-compat`

`deepseek` 适配器继承 `openai-compat`，只多了默认值与参数适配：

| 项 | 默认值 | 说明 |
|---|---|---|
| `base_url` | `https://api.deepseek.com/v1` | 只填 `https://api.deepseek.com` 会自动补 `/v1` |
| `models` | `["deepseek-flash", "deepseek-v4-pro"]` | `/v1/models` 与渠道选路用它 |
| `thinking` | `{"type": "enabled"}` | 渠道默认开启思考；请求里显式带 `thinking` 时以请求为准；渠道写 `thinking: null` 可关闭默认注入 |
| `reasoning_effort` | `"high"` | `low / high / max`；请求显式带时以请求为准 |

一个渠道只填 `api_key` 就能跑。上游 4xx/5xx 会把原始响应体前 500 字写进 `last_error`（如 `400 Missing reasoning_content ...`），方便直接定位。

## 2. 添加渠道

管理台 `http://<服务器>:3000/admin` → **渠道** → 新增：

- 名称：`deepseek-key1`
- 类型：`deepseek`
- 模型：`deepseek-flash,deepseek-v4-pro`（或只填要用的）
- 优先级 `priority`：越小越优先（主备分层）
- 权重 `weight`：同优先级多 Key 轮询用（如 3 个 Key 各 weight=1 → 平滑轮询）
- 并发上限 `max_concurrency`：官方账号限流时按账号设置（0=不限）
- 配置 JSON：`{"api_key": "sk-你的DeepSeek官方Key"}`（可选覆盖 `base_url` / `models` / `thinking` / `reasoning_effort` / `timeout`）

**多 Key 轮询**：建多个 `deepseek` 渠道、同 `priority`、同 `weight`，RevGate 会平滑加权轮询；某个 Key 挂掉（401/429/5xx）且发生在首 token 前时自动切到下一个候选并累计 `fail_count`，达到 `fail_limit` 自动摘除，管理台 PATCH `enabled=true` 可手动救回。

管理 API 等价写法（`X-Admin-Token` 为 `admin.token`）：

```bash
curl -X POST http://127.0.0.1:3000/admin/api/channels \
  -H "X-Admin-Token: change-me-please" -H "Content-Type: application/json" \
  -d '{"name":"deepseek-key1","type":"deepseek","priority":10,"weight":1,"config":{"api_key":"sk-你的Key"}}'
```

然后 **令牌** → 生成 API Key（`sk-rev-...`，可设 `quota_tokens` / `rpm_limit`）。

## 3. 客户端接入

### 3.1 OpenAI 协议客户端（任意 OpenAI SDK / ChatBox / One API 下游）

- Base URL：`http(s)://<你的域名或IP>:3000/v1`
- API Key：RevGate 生成的 `sk-rev-...`
- 模型：`deepseek-flash` / `deepseek-v4-pro`

```python
from openai import OpenAI
client = OpenAI(api_key="sk-rev-xxxx", base_url="http://127.0.0.1:3000/v1")
resp = client.chat.completions.create(
    model="deepseek-v4-pro",
    messages=[{"role": "user", "content": "你好"}],
    tools=[{"type": "function", "function": {"name": "get_weather", "parameters": {"type": "object", "properties": {"city": {"type": "string"}}}}}],
)
```

请求里 `thinking`、`reasoning_effort`、`tools`、`tool_choice` 等字段原样透传给 DeepSeek；响应里的 `reasoning_content` 与 `tool_calls`（流式 `delta.tool_calls` / 非流式 `message.tool_calls`）原样返回。带 `tools` 的请求不参与响应缓存。

### 3.2 Claude Code（Anthropic `/v1/messages`）

Claude Code 走 Anthropic Messages 协议，把环境变量指向网关即可（**未在真实 Claude Code 客户端上验证**，仅按协议事件与字段逐项对齐）：

```bash
export ANTHROPIC_BASE_URL="http://<你的域名或IP>:3000"
export ANTHROPIC_AUTH_TOKEN="sk-rev-xxxx"
export ANTHROPIC_MODEL="deepseek-v4-pro"
export ANTHROPIC_SMALL_FAST_MODEL="deepseek-flash"
```

RevGate 会把 Claude Code 发来的 Anthropic 请求翻译成 DeepSeek 的 OpenAI 格式：

| Claude Code 发来 | RevGate 转成 |
|---|---|
| `tools`（含 `input_schema`） | OpenAI `tools[].function`；无 `input_schema` 的服务端内置工具会被跳过 |
| `tool_choice: auto / any / tool / none` | `"auto"` / `"required"` / `{"type":"function","function":{"name":...}}` / `"none"` |
| assistant `thinking` 块 | `reasoning_content` |
| assistant `tool_use` 块 | `tool_calls` |
| user `tool_result` 块 | `role:"tool"` 消息（`tool_call_id` = `tool_use_id`） |
| `thinking: {"type":"enabled"/"disabled"}` | DeepSeek `thinking: {"type":"enabled"/"disabled"}` |
| `output_config.effort`（low/medium/high/max） | `reasoning_effort`（`medium` 归一到 `high`） |

DeepSeek 响应侧：`reasoning_content` → Anthropic `thinking` 块（带确定性合成 `signature`，Claude Code 原样回传，下一轮被还原回 `reasoning_content`）；`tool_calls` → `tool_use` 块（流式用 `input_json_delta` 逐段下发）。如果历史 assistant 带 `tool_use` 但没有 thinking 块，RevGate 默认补 `reasoning_content: ""` 以满足 DeepSeek 带 tools 时的 400 校验（由 `gateway.inject_reasoning_content` 控制，默认 `true`）。

> 若 Claude Code 侧关掉了思考模式，或客户端丢弃了 thinking 块，DeepSeek 仍可能因为这些消息没有 `reasoning_content` 而报 400；此时保持 `gateway.inject_reasoning_content: true`（默认）即可兜底。如果你把同一个网关同时接给**严格拒绝未知字段**的上游（如 OpenAI 官方），可把该项设为 `false`。

### 3.3 curl 快速自检

```bash
# OpenAI 协议
curl -N http://127.0.0.1:3000/v1/chat/completions \
  -H "Authorization: Bearer sk-rev-xxxx" -H "Content-Type: application/json" \
  -d '{"model":"deepseek-flash","messages":[{"role":"user","content":"你好"}],"stream":true}'

# Anthropic 协议
curl -N http://127.0.0.1:3000/v1/messages \
  -H "x-api-key: sk-rev-xxxx" -H "anthropic-version: 2023-06-01" -H "Content-Type: application/json" \
  -d '{"model":"deepseek-flash","max_tokens":256,"stream":true,"messages":[{"role":"user","content":"你好"}]}'
```

## 4. 配置示例（config.yaml 关键段）

```yaml
gateway:
  first_token_timeout: 30          # 秒；DeepSeek 思考模式首字可能偏慢，必要时调大到 60
  inject_reasoning_content: true
cache:
  enabled: true
  ttl: 300
  max_items: 500
adapters:
  deepseek:
    base_url: https://api.deepseek.com/v1
    models: ["deepseek-flash", "deepseek-v4-pro"]
    thinking: {type: enabled}
    reasoning_effort: high
```

## 5. 服务器部署（粘贴给 OrcaTerm AI 的自然语言指令）

按用户偏好，运维操作直接给可粘贴给 **OrcaTerm AI** 的自然语言指令，不用手敲命令：

> 帮我在服务器上部署 RevGate（Python 3.12 + FastAPI 服务）：把 revgate-0.3.0 源码包上传到 `/opt/revgate` 并解压（已存在则先备份 data/config.yaml 再覆盖代码，不要删 data 目录）；确认有 uv（没有就安装），在 `/opt/revgate` 执行 `uv sync`；复制 config.example.yaml 为 config.yaml（已有则保留），把 admin.token 改成随机强口令；用 systemd 创建服务 revgate（WorkingDirectory=/opt/revgate，ExecStart=uv run revgate-server，配置 REVGATE_HOST=127.0.0.1、REVGATE_PORT=3000，开机自启，异常自动重启）；在 Nginx 给 `https://<我的域名>/revgate/` 做反向代理到 127.0.0.1:3000，关闭 proxy_buffering 和 proxy_cache，proxy_read_timeout 600s，并给出可用的反代配置；最后用 curl 请求 `/healthz` 和 `/admin` 确认 200。

补充说明：

- 裸机部署保持 `127.0.0.1` 监听、由 Nginx 反代；不要把 3000 端口直接对公网开放（管理台无图形验证码，务必改掉默认 token，最好加 IP 白名单或只在 VPN/内网访问）。
- 服务器是 Docker 环境时用仓库自带 `docker compose up -d --build`（**未验证**：编写环境无 Docker，首次请本地 build 一次）。
- 备份只需备份 `data/revgate.db`（sqlite）与 `config.yaml`。

## 6. 排障速查

| 现象 | 原因与处理 |
|---|---|
| 上游 400 `Missing reasoning_content` / 类似提示 | 请求带 `tools` 且历史 assistant 消息没带 `reasoning_content`。走 `/v1/messages` 时确认 `gateway.inject_reasoning_content: true`；走 `/v1/chat/completions` 时客户端需要把上一轮返回的 `reasoning_content` 原样带回 assistant 消息 |
| 思考模式参数不生效 | DeepSeek 思考模式下 `temperature` 等不生效；想调思考深度用 `reasoning_effort: low/high/max`，或 `thinking: {"type":"disabled"}` 关闭 |
| 首 token 超时被换渠道 | 思考模式长思考可能超过 `gateway.first_token_timeout`（默认 30s），调到 60 或更高；管理台日志里看 `last_error` 是否为「首 token 超时」 |
| 429 | 可能是 DeepSeek 官方限流（多渠道/降低并发），也可能是 RevGate 的 Key `rpm_limit` / `quota_tokens` 触发（错误码 `rate_limit_exceeded` / `quota_exceeded`） |
| Claude Code 工具调用后第二轮报 400 | 看是否客户端把 thinking 块丢掉了；保持 `inject_reasoning_content: true` 兜底，并检查网关日志中实际发往上游的 messages |
| 渠道被摘除（healthy=false） | 修复后管理台编辑该渠道并把启用开关重新打开（PATCH enabled=true 会同时复位 healthy/fail_count/last_error） |