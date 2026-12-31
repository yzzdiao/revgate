# RevGate

自研的 LLM 逆向网关（对标 free-one-api 的「逆向库适配器平台」内核 + OpenAI/Anthropic 双协议入口 + 可插拔适配器，原生适配反代 DeepSeek 网页版与官方 API）：把多个上游（DeepSeek 网页版逆向、DeepSeek 官方 API、任意 OpenAI 兼容服务……）统一成标准 `/v1/chat/completions` 与 `/v1/messages`，自带渠道管理（含模型映射）、适配器能力声明与过滤、会话复用、失败切换、心跳巡检、配额/限速、缓存、用量统计和管理台。

- 定位上对标 [RockChinQ/free-one-api](https://github.com/RockChinQ/free-one-api)，但是 **clean-room 重写**，不复制其任何代码：free-one-api 是 AGPL-3.0（对外提供服务即触发传染），本项目用 MIT，方便你长期迭代、闭源、商用。
- 技术栈：Python 3.12 + FastAPI + SQLAlchemy 2（async）+ Alembic + uv workspace + pytest。
- 当前版本 **v0.8.12**，154 个测试全绿。
- **主要用途：反代 DeepSeek —— 网页版逆向为主（B）、官方 API 为辅（A）**：
  - B：`deepseek-web` 适配器（`userToken` + 本地 wasm 解 PoW + SSE JSON-Patch 增量 + 多轮会话复用，支持深度思考/联网搜索/专家模式组合），部署见 [docs/deepseek-web.md](docs/deepseek-web.md)；
  - A：`deepseek` 适配器（官方 API，带 tools/thinking，Claude Code 经 `/v1/messages` 直连），部署见 [docs/deepseek.md](docs/deepseek.md)；
  - W：`workbuddy` 适配器（腾讯 WorkBuddy，直连 `/v2/chat/completions`，**原生 tools / 思考流**，控制台「我的 WorkBuddy」浏览器授权登录一次后自动续期，也支持 API Key）；
- 两个渠道用同一客户端模型名 + 不同 priority 即构成「B 主 A 辅」自动兜底：纯对话先走网页版，失败同请求切换到官方 API；带 `tools` 的请求凭**能力过滤**自动跳过网页版直达官方 API。

## 多用户与隔离（v0.6+）

- **账号体系**：打开控制台首页即可注册/登录（用户名 + 密码，Cookie 会话 30 天）；`/admin` 仍可用 `admin.token` 管理员口令进入。
- **每人独立令牌**：用户的 API Key 只挂在自己名下，只能看到和管理自己的令牌、日志与用量；管理员在「令牌 / 用户」页看全局。
- **每人独立上游**：普通用户在「我的 DeepSeek」里用 **DeepSeek 邮箱 + 密码** 登录（服务端换取 userToken，不保存密码）或粘贴 userToken，系统自动创建归属该用户的 `deepseek-web` 渠道；其他用户的令牌无法路由到它（系统共享渠道仍所有人可用）。响应缓存按 Key 隔离。

## 和 free-one-api 的差异

| 能力 | free-one-api | RevGate v0.4 |
|---|---|---|
| 许可证 | AGPL-3.0 | **MIT**（可闭源商用） |
| Web 框架 | Quart | FastAPI |
| 适配器扩展 | 直接改源码 | `@register_adapter` + `plugins:` dotted path；**支持热重载，不重启进程** |
| 失败切换 | 只有心跳自动禁用 | **热路径失败自动切下一候选** + **首 token 超时切换** + 心跳巡检，三保险 |
| 负载均衡 | 硬过滤 + `lastUseTime − 在途×5s` 打分 | 优先级分层 + **层内 `balanced`（最近使用 + 在途惩罚，默认）或 `priority`（平滑加权轮询）二选一** |
| 模型名映射 | `channel.model_mapping` | **`channel.model_mapping`**：客户端名→上游名，映射键也计入渠道可接模型与 `/v1/models` |
| 适配器合同 | 能力声明 4 bool + `config_comment` + `supports_model` 可覆盖 | **同等能力声明**（`function_call_supported/stream_mode_supported/multi_round_supported/supported_path` + `config_comment`）；带 tools 的请求按能力硬过滤 |
| 会话型适配器 | 会话索引/续写判定在适配器内部 | **`ConversationStore` 公共骨架** + `deepseek-web` 真实实现（首条 user 指纹 + 上轮 assistant 回放一致才续用远端会话，否则全量历史拼 prompt 新建） |
| 渠道并发保护 | 无 | **max_concurrency**，忙时自动跳过该候选 |
| 协议 | OpenAI SSE | OpenAI `/v1/chat/completions` + **Anthropic `/v1/messages`**（流式/非流式，含 tools / thinking 双向映射） |
| 额度与限速 | 无 | Key 级 **tokens 配额** + **RPM 滑动窗口限速**，超限 429 |
| 响应缓存 | 无 | 相同请求 TTL 内直接复用（命中不记日志、不耗额度），流式命令式可命中重放 |
| 用量统计 | 无 | 按日 / 按 Key / 按渠道聚合 tokens |
| 存储迁移 | 手工 | **Alembic 迁移**，启动自动 upgrade；预留 Postgres（`revgate-core[postgres]`） |
| 管理台 | Vue 前端需构建 | 单文件原生 HTML，无构建，`/admin` 直接托管 |

## 架构

```
客户端(OpenAI SDK / Anthropic SDK / curl)
        │  Authorization: Bearer sk-rev-...  或  x-api-key: sk-rev-...
        ▼
┌────────────────────────────── revgate-server ──────────────────────────────┐
│  /v1/chat/completions   /v1/messages（Anthropic 协议翻译层）                │
│        │                                                                   │
│        ├─ 1) 鉴权：sha256(key) 查 api_keys                                  │
│        ├─ 2) 配额/RPM 检查（超限 → 429；注意在查缓存之前）                    │
│        ├─ 3) 缓存查找（model+messages+采样参数 → hash；命中直接重放）         │
│        └─ 4) GatewayService.chat_stream()                                  │
│                 │ 能力过滤：带 tools 只留 function_call_supported=true 的渠道  │
│                 │ Balancer.candidates(model)  priority 分层                 │
│                 │   层内 balanced（last_used+5s×inflight 升序，默认）或 priority（WRR）│
│                 │ 跳过 max_concurrency 已满的候选                           │
│                 │ model_mapping 改写 req.model → 取渠道缓存的适配器实例         │
│                 │ 逐个尝试 Adapter.chat(req) → Delta ...                    │
│                 │   首个 Delta 前失败 / 首 token 超时 → 换下一个候选         │
│                 │   首个 Delta 后失败 → 无法无感切换，终止并记 error         │
│                 │ 成功/失败回写 healthy、写 RequestLog（含 tokens）          │
│                 │ 成功时累加 api_keys.used_tokens                           │
│        ▼                                                                   │
│  SSE 帧 / 完整 JSON（按入口协议：OpenAI chunk 或 Anthropic event）           │
│                                                                            │
│  Watchdog 后台任务：定时 adapter.test()，连续失败 fail_limit 次 → healthy=false│
│  /admin/api/* 管理 API：渠道/Key/日志/统计/适配器热重载 + /admin 管理台       │
└────────────────────────────────────────────────────────────────────────────┘
```

### 目录结构（uv workspace，根虚拟环境统一管理）

```
revgate/
├── pyproject.toml                 # workspace 根：members + dev 依赖 + pytest 配置
├── uv.lock / alembic.ini / config.example.yaml / Dockerfile / docker-compose.yml
├── packages/
│   ├── revgate-core/              # 领域核心，无 HTTP 框架依赖
│   │   └── src/revgate_core/
│   │       ├── config.py          # AppConfig（含 gateway.balance_strategy/cache）+ 环境变量覆盖
│   │       ├── adapter.py         # Adapter 协议（含能力声明）、ChatRequest/Delta、注册表、插件加载、热重载
│   │       ├── models.py          # ORM：Channel（含 model_mapping）/ ApiKey / RequestLog
│   │       ├── db.py              # async engine + Alembic upgrade head
│   │       ├── balancer.py        # 模型映射工具 + priority 分层 + balanced / 平滑加权轮询
│   │       ├── cache.py           # TTLCache + 请求指纹 make_cache_key
│   │       ├── service.py         # 鉴权/限额/适配器实例缓存/能力过滤/model_mapping/转发/失败切换/日志
│   │       ├── watchdog.py        # 心跳巡检
│   │       ├── security.py
│   │       └── migrations/        # Alembic env.py + versions/{0001_baseline,0002_channel_model_mapping}.py
│   └── revgate-adapters/          # 内置适配器
│       └── src/revgate_adapters/
│           ├── openai_compat.py   # 正规渠道：任意 OpenAI 兼容上游直通
│           ├── deepseek.py        # DeepSeek 官方专用 API（A 通道；默认 base_url/models/thinking/reasoning_effort）
│           ├── deepseek_web.py    # DeepSeek 网页版逆向（B 通道；wasm PoW + SSE 增量 + 会话复用）
│           ├── session.py         # 会话型适配器公共骨架：ConversationStore / plan_turn / commit
│           ├── web_session.py     # 网页会话型逆向适配器「模板」
│           └── mock_echo.py       # 本地回显，联调/测试用
├── apps/
│   └── revgate-server/
│       └── src/revgate_server/
│           ├── app.py             # create_app 工厂 + lifespan（启动 watchdog）
│           ├── routes_openai.py   # /v1/models、/v1/chat/completions
│           ├── routes_anthropic.py# /v1/messages（Claude Code / Cline 直连）
│           ├── routes_admin.py    # /admin/api/*
│           ├── schemas.py
│           └── static/admin.html  # 单文件管理台
├── examples/custom_relay.py       # 自定义插件适配器示例
├── docs/{architecture,adapter-guide,deepseek,deepseek-web,free-one-api-study}.md
├── CHANGELOG.md
├── deploy/                        # 服务器部署件：Nginx 反代配置（HTTP/HTTPS）+ HTTPS 启用脚本
└── tests/                         # 110 个测试
```

## 快速开始

```bash
cd revgate
uv sync                                   # 一次装齐 workspace 全部依赖
cp config.example.yaml config.yaml        # 改掉 admin.token
uv run revgate-server                     # 默认读 ./config.yaml，监听 127.0.0.1:3000
uv run revgate-server --reload            # 开发模式：改代码自动重载
uv run pytest -q                          # 跑测试
```

打开 `http://127.0.0.1:3000/admin` 输入 `admin.token`：**渠道** → 新增渠道（选适配器类型自动带出配置模板）；**令牌** → 生成 API Key（明文只显示一次，可设配额与 RPM）。

**OpenAI SDK**

```python
from openai import OpenAI

client = OpenAI(api_key="sk-rev-xxxx", base_url="http://127.0.0.1:3000/v1")
resp = client.chat.completions.create(model="deepseek-chat", messages=[{"role": "user", "content": "你好"}])
print(resp.choices[0].message.content)
```

**Anthropic SDK（Claude Code / Cline 等直接改 base_url 即可）**

```python
import anthropic

client = anthropic.Anthropic(api_key="sk-rev-xxxx", base_url="http://127.0.0.1:3000")
msg = client.messages.create(
    model="deepseek-chat", max_tokens=512,
    system="你是助手", messages=[{"role": "user", "content": "你好"}],
)
print(msg.content[0].text)
```

`/v1/messages` 支持：`system`（字符串/块数组）、`messages` 的 `text` 块、`temperature/top_p/max_tokens/stop_sequences`、`stream`、**`tools/tool_choice`**（`tool_use`↔`tool_calls`、`tool_result`↔`role:"tool"`）、**`thinking` 块**（↔ 上游 `reasoning_content`，带合成 `signature` 供客户端原样回传）以及 `thinking`/`output_config.effort` → DeepSeek `thinking`/`reasoning_effort`。`stop_reason` 映射：`stop→end_turn`、`length→max_tokens`、`tool_calls→tool_use`。带 `tools` 的请求**不参与响应缓存**。

**curl 流式**

```bash
curl -N http://127.0.0.1:3000/v1/chat/completions \
  -H "Authorization: Bearer sk-rev-xxxx" -H "Content-Type: application/json" \
  -d '{"model":"deepseek-chat","messages":[{"role":"user","content":"你好"}],"stream":true}'
```

## 配置（config.yaml）

| 键 | 说明 |
|---|---|
| `server.host / port` | 监听地址；裸机放在反代后面保持 `127.0.0.1` |
| `server.cors_origins` | 允许跨域调用 `/v1/*` 与 `/admin/api/*` 的来源列表，默认 `["*"]`（浏览器端聊天客户端直连 API 需要）；`[]` 关闭；环境变量 `REVGATE_CORS_ORIGINS`（逗号分隔） |
| `admin.token` | 管理台密码 / `X-Admin-Token`。**务必改掉默认值** |
| `database.url` | 默认 sqlite；换 Postgres 用 `postgresql+asyncpg://...`（需装 `revgate-core[postgres]`） |
| `watchdog.*` | 心跳巡检开关、周期、单渠道超时、连续失败摘除阈值 |
| `gateway.first_token_timeout` | 首 token 超时秒数（默认 30，0=不限）；超时即判该渠道失败并切下一个 |
| `gateway.balance_strategy` | 同优先级内的调度策略：`balanced`（默认，最近使用时间 + 在途请求数×5s 惩罚，适合网页会话渠道）/ `priority`（平滑加权轮询，适合官方 API 多 Key 池）；环境变量 `REVGATE_BALANCE_STRATEGY` |
| `gateway.inject_reasoning_content` | 默认 `true`：Anthropic→OpenAI 翻译时给带 `tool_calls` 的历史 assistant 消息补 `reasoning_content`（DeepSeek 带 tools 强制要求回传，缺失 400）；上游严格拒绝未知字段时设 `false` |
| `cache.enabled / ttl / max_items` | 响应缓存开关、TTL 秒数、容量上限（LRU 淘汰） |
| `plugins` | 额外适配器模块 dotted path 列表；`POST /admin/api/adapters/reload` 可热重载 |
| `adapters.<type>` | 每个适配器类型的全局默认配置，渠道自身 config 覆盖它 |

环境变量覆盖：`REVGATE_HOST`、`REVGATE_PORT`、`REVGATE_ADMIN_TOKEN`、`REVGATE_DATABASE_URL`、`REVGATE_CONFIG`、`REVGATE_BALANCE_STRATEGY`、`REVGATE_CORS_ORIGINS`。

**渠道级字段**（管理 API / 管理台）：`priority`（越小越优先，跨策略都是第一分组条件）、`model_mapping`（`{"客户端模型名":"上游模型名"}`，映射的键也算渠道可接模型）、`weight`（仅 `priority` 策略同优先级内生效）、`max_concurrency`（0=不限，满时请求跳到下一候选）。管理台渠道列表支持**编辑**（改配置/映射/优先级/模型等，保存走 PATCH；改 `config` 会复位健康状态，换 token 后无需删建）。
**Key 级字段**：`quota_tokens`（用量上限，0=不限，超限 429 `quota_exceeded`）、`rpm_limit`（每分钟请求上限，0=不限，超限 429 `rate_limit_exceeded`）。

## 数据库迁移

启动时会自动 `alembic upgrade head`（首次启动即建表）。手工操作：

```bash
uv run alembic upgrade head                    # 升级到最新
uv run alembic revision --autogenerate -m "xxx" # 改了 models.py 后生成新迁移
uv run alembic downgrade -1                    # 回退一步
```

> 用 REVGATE_DATABASE_URL 可指向别的库。v0.1 时代用 `create_all` 建过的 sqlite 文件（如有）请删掉重建，v0.2 起由 Alembic 接管。

## 部署

生产部署（Docker 构建 + 非 root 运行 + 健康检查 + Nginx HTTPS 反代 + acme 证书 + 密钥/凭据服务端落地）完整步骤见 **[docs/deploy.md](docs/deploy.md)**，要点：

```bash
# 服务器上：/opt/revgate 放代码 + .env（REVGATE_ADMIN_TOKEN=...）+ config.yaml + data/
cd /opt/revgate && docker compose up -d --build   # 镜像内已含 wasmtime（deepseek-web 解 PoW 用）
docker compose ps                                  # 等 healthy；服务只监听 127.0.0.1:8787
```

反向代理要点（SSE 必须关缓冲，仓库内 `deploy/nginx-revgate-ssl.conf` 已按此写好）：

```nginx
location / {
    proxy_pass http://127.0.0.1:8787;
    proxy_http_version 1.1;
    proxy_buffering off;
    proxy_cache off;
    proxy_read_timeout 600s;
    add_header X-Accel-Buffering no;
}
```

## 二次开发

- 新增适配器 4 步：见 `docs/adapter-guide.md`（`web_session.py` 是复制即用的模板，`examples/custom_relay.py` 是插件示例）。
- 改完适配器不用重启：管理台「重载适配器」或 `POST /admin/api/adapters/reload`。
- 改了 `models.py` 记得 `uv run alembic revision --autogenerate -m "..."` 生成迁移。
- 详细设计取舍见 `docs/architecture.md`，版本变更见 `CHANGELOG.md`。

## 路线图

- **v0.1**：OpenAI 兼容接口、渠道/Key/日志、失败切换、心跳巡检、管理台、3 个内置适配器
- **v0.2**：Anthropic `/v1/messages`、响应缓存、Key 配额与 RPM、渠道并发上限、首 token 超时切换、平滑加权轮询、用量统计、Alembic 迁移 + Postgres 预留、适配器热重载、管理台升级
- **v0.3**：工具调用（OpenAI `tool_calls` 透传 + Anthropic `tools`/`tool_use`/`tool_result` 双向翻译，流式/非流式）、Anthropic `thinking` 块 ↔ `reasoning_content` 流式映射、`deepseek` 专用适配器、带 tools 跳过缓存
- **v0.4（当前）**：纠偏回归「逆向适配器平台」——适配器能力声明（能力过滤）、`channel.model_mapping`（迁移 0002）、`balanced` 调度策略（默认，对齐 free-one-api 的最近使用+在途打分思路）、`ConversationStore` 会话型适配器骨架、**`deepseek-web` 网页版逆向适配器**（wasm PoW + SSE JSON-Patch 增量 + 思考/搜索/专家模式 + 多轮会话复用）、适配器实例缓存（会话状态跨请求存活）、管理台能力提示/模型映射编辑、`/admin/api/adapters/{type}` 详情
- **v0.5（当前）**：生产部署就绪——Docker 镜像改为 pip 安装 + 含 wasmtime 可选依赖 + 非 root + `/healthz` HEALTHCHECK、compose 必填管理口令 + 127.0.0.1 绑定、`server.cors_origins` 跨域（浏览器客户端直连）、管理台**渠道编辑**（PATCH，改 config 复位健康状态）、`deploy/` Nginx HTTP/HTTPS 反代配置与幂等 HTTPS 启用脚本、`docs/deploy.md` 服务器部署手册
- **v0.6**：多节点部署（共享 Postgres + 分布式 RPM/会话外置）、`/v1/responses` 协议翻译、网页版适配器的提示词工具协议（可选）、管理台体验升级
- **v0.7**：Prometheus 指标、日志导出与按 Key 计费账单、AES 加密存储渠道凭据

## 合规与边界

- 本项目为原创 clean-room 实现，MIT 协议；设计思路参考 free-one-api 但**不含其任何代码**（free-one-api 为 AGPL-3.0）。
- `deepseek-web` 只走 chat.deepseek.com 网页端的正常接口流程（登录态 + 站点自身的 PoW 校验），不逆向私有加密协议、不绕验证码/风控、不伪造浏览器指纹；`sha3_wasm_bg.wasm` 与 `user_token` 均由使用者自行从浏览器取得，不随仓库分发。请低频、个人自用。
- 用逆向适配器访问第三方服务可能违反该服务条款、存在封号/接口失效风险，请自行评估；不要在对外收费产品里把 SLA 押在逆向渠道上（对外商业化走 `deepseek` / `openai-compat` 正规渠道）。
- 管理端默认口令必须改；建议反代加 IP 白名单或仅内网访问 `/admin`。