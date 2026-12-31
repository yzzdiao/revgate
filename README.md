# RevGate

### 还在用别人的中转站？你自己的账号，就是最好的中转站。

**把 DeepSeek、WorkBuddy、豆包、Muse……你手里的账号，统统变成自己的 API Key。**

![license](https://img.shields.io/badge/license-All%20Rights%20Reserved-red)
![python](https://img.shields.io/badge/Python-3.12%2B-3776AB?logo=python&logoColor=white)
![fastapi](https://img.shields.io/badge/FastAPI-async-009688?logo=fastapi&logoColor=white)
![tests](https://img.shields.io/badge/tests-154%20passed-brightgreen)
![version](https://img.shields.io/badge/version-v0.8.12-blue)
![self--hosted](https://img.shields.io/badge/self--hosted-one%20command-ff69b4)

> 花 5 分钟自建一个只属于你的 LLM 网关：DeepSeek 网页版对话随手用、WorkBuddy / 豆包免费额度吃满，对外只吐一个 `sk-rev-xxx`，OpenAI SDK、Claude Code、Cline、各种聊天客户端全部直连。
> —— 不用再给中转站交差价，不用担心模型被掺水、Token 被偷看，更不怕哪天商家跑路。

---

## 为什么别再用中转站了？

| | 公共中转站 | **自建 RevGate** |
|---|---|---|
| 谁在赚差价 | 中间商按 Token 加价 | **没有中间商，花的是你自己账号的免费额度** |
| 模型真假 | 可能悄悄降级、掺水、限并发 | **你账号里是什么模型，给你的就是什么** |
| 数据隐私 | 对话明文过别人的服务器 | **全程跑在自己服务器上** |
| 稳定性 | 商家跑路 / 封号 / 涨价你说了算不了 | **渠道、Key、限速、缓存全在你手里** |
| 账号闲置 | 手机 App 里的 DeepSeek / WorkBuddy / 豆包白放着 | **全部汇总成同一个 API Key，哪个有额度用哪个** |
| 额外能力 | 通常只有个转发 | **失败切换、会话复用、配额限速、用量统计、多用户控制台** |

**免费额度到底够不够？** 以常见用法为例：

- **DeepSeek 网页版**：日常对话无限聊，绑上后直接当 `deepseek-chat` 用；
- **腾讯 WorkBuddy**：账号自带免费额度，还送 42+ 个模型（DeepSeek-V4.1-Flash、GLM-5.4、Kimi-K3.1-Pro、MiniMax-M4、混元……），**原生支持工具调用与思考流**；
- **豆包（内置网页版适配器）**：控制台「我的豆包」扫码一键登录，或用脚本复用你已登录的浏览器会话一键回传 Cookie 即接入，`doubao-web` 快速回答 / `doubao-web-think` 深度思考；**Muse 等**用 `openai-compat` 接你自己的 Key 或网关，或按 [docs/adapter-guide.md](docs/adapter-guide.md) 写个新适配器，**热加载即生效**；
- 不够时再叠一个 DeepSeek 官方 API 渠道兜底，同一模型名多渠道按优先级自动切换。

> 一句话：**模型来源是你自己的账号，API 出口是你自己的服务器，Key 是你自己发的。**

---

## 它是什么

RevGate 是一个自建、可插拔、支持 **OpenAI / Anthropic 双协议** 的 LLM 聚合网关：

- 把散落在各处的上游渠道统一收口成标准 `/v1/chat/completions` 与 `/v1/messages`；
- 同一套 Key、同一套模型名对外，背后自动完成 **能力过滤 → 负载均衡 → 失败切换 → 缓存 → 用量统计**；
- 作者从零原创实现，主打「逆向适配器平台」内核：把网页版 / 客户端账号变成标准 API 渠道，基于 **FastAPI 异步栈 + 热插拔适配器 + 生产可用的多用户控制台**。

---

## 核心能力

- **双协议原生入口**：OpenAI `/v1/chat/completions` + Anthropic `/v1/messages`，Claude Code / Cline / 任意 SDK 只改 `base_url` 就能直连。
- **零重启扩渠道**：`@register_adapter` + 插件 dotted path，管理台点「重载适配器」即可热加载新适配器。
- **三保险失败切换**：首个 token 前失败自动换下一候选、首 token 超时切换、定时心跳巡检摘除不健康渠道。
- **能力过滤，不踩坑**：适配器自声明是否支持工具调用 / 流式 / 多轮；带 `tools` 的请求自动跳过不支持的上游。
- **会话型逆向适配器骨架**：`ConversationStore` 判断能否续用远端会话，能续就续、不能续就全量历史重拼。
- **多用户隔离**：每人独立 Key、独立上游账号、独立用量，互不串流；管理员一个后台看全局。
- **完整的「够用」工程化**：模型映射、priority 分层 + 加权轮询 / 最近使用打分、并发上限、TTL 缓存、Key 配额与 RPM、按日用量统计、Alembic 迁移。
- **单文件控制台**：原生 HTML，无需前端构建，`/admin` 直接打开就能管渠道、管 Key、管用户、管 WorkBuddy 授权登录、管豆包 Cookie 绑定。

---

## 支持的渠道（内置适配器）

| 适配器类型 | 说明 | Tools / 思考流 | 亮点 |
|---|---|---|---|
| `deepseek-web` | DeepSeek 网页版逆向（chat.deepseek.com） | 纯对话 | 控制台扫码 / 浏览器脚本一键回传 `userToken`（复用已登录会话、不影响手机端）+ 本地 wasm 解 PoW + SSE 增量 + 多轮会话复用，深度思考 / 联网搜索 / 专家模式 |
| `deepseek` | DeepSeek 官方 API | ✅ / ✅ | 官方 Key 直连，支持 `thinking` ↔ `reasoning_content` |
| `workbuddy` | 腾讯 WorkBuddy（workbuddy.cn） | ✅ / ✅ | OAuth 插件授权登录 + 自动续期；API Key 兜底；原生 function calling；一账号 42+ 模型 |
| `doubao-web` | 豆包网页版逆向（www.doubao.com） | 纯对话（思考流）/ 工具调用提示词模拟 | 控制台扫码一键绑定（自动取 Cookie）、Cookie 直连 SSE；深度思考开关（`doubao-web-think`）；一账号无限对话 |
| `openai-compat` | 任意 OpenAI 兼容上游 | ✅ / ✅ | 透传；Muse、OneAPI、NewAPI、vLLM、Ollama 都能接 |
| `mock-echo` | 本地回显 | — | 本地联调与测试 |

> 渠道可叠加：同一客户端模型名挂多个渠道 + 不同 `priority`，即可实现「网页版为主、官方 API 兜底」。

---

## 30 秒看懂架构

```
你的客户端（OpenAI SDK / Anthropic SDK / Claude Code / Cline / curl / DSH…）
        │  Authorization: Bearer sk-rev-...  或  x-api-key: sk-rev-...
        ▼
┌──────────────────────────── revgate-server ────────────────────────────┐
│  /v1/chat/completions                 /v1/messages（Anthropic 协议层）   │
│        │                                                                 │
│        ├─ 1) 鉴权：sha256(key) 查 api_keys                               │
│        ├─ 2) 配额 / RPM 检查（超限 429）                                  │
│        ├─ 3) 响应缓存查找（model+messages+采样参数 hash；带 tools 跳过）  │
│        └─ 4) GatewayService.chat_stream()                               │
│                 │ 能力过滤：带 tools 只留 function_call_supported 的渠道  │
│                 │ 负载均衡：priority 分层 + balanced / 平滑加权轮询        │
│                 │ 跳过 max_concurrency 已满的候选                        │
│                 │ model_mapping 改写模型名 → 取渠道缓存适配器实例         │
│                 │ 逐个尝试 Adapter.chat(req) → 流式 Delta               │
│                 │   首 token 前失败/超时 → 自动切换下一候选              │
│                 │ 回写 healthy、记录请求日志（含 tokens）、累加用量       │
│        ▼                                                                 │
│  SSE 帧 / 完整 JSON（按客户端协议输出）                                   │
│                                                                         │
│  Watchdog 后台巡检：定时 adapter.test()，连续失败即摘除                    │
│  /admin/api/*：渠道 / Key / 用户 / 日志 / 统计 / 适配器热重载 / 控制台     │
└─────────────────────────────────────────────────────────────────────────┘
```

### 目录结构（uv workspace，根虚拟环境统一管理）

```
revgate/
├── packages/
│   ├── revgate-core/          # 领域核心（无 HTTP 框架依赖）
│   │   ├── adapter.py         # Adapter 协议（能力声明）、ChatRequest/Delta、注册表
│   │   ├── service.py         # 鉴权/限额/缓存/路由/失败切换/日志
│   │   ├── balancer.py        # 模型映射 + priority 分层 + 两种调度策略
│   │   ├── cache.py           # TTL 缓存与请求指纹
│   │   ├── models.py / db.py  # ORM + async engine + Alembic
│   │   └── migrations/        # Alembic 版本脚本
│   └── revgate-adapters/      # 内置适配器
│       ├── deepseek_web.py    # 网页版逆向（PoW + SSE + 会话复用）
│       ├── deepseek.py        # DeepSeek 官方 API
│       ├── workbuddy.py       # 腾讯 WorkBuddy（直连协议 + 指纹规避）
│       ├── doubao_web.py      # 豆包网页版逆向（Cookie + SSE + 深度思考）
│       ├── openai_compat.py   # 任意 OpenAI 兼容上游
│       └── web_session.py     # 网页会话型适配器模板
├── apps/revgate-server/
│   └── src/revgate_server/
│       ├── app.py             # FastAPI 工厂 + lifespan
│       ├── routes_openai.py / routes_anthropic.py / routes_admin.py
│       ├── routes_user.py     # 用户自助（绑定自己的上游、令牌）
│       ├── workbuddy_auth.py  # OAuth 登录/轮询/续期
│       └── static/console.html# 单文件控制台（无构建）
├── deploy/                    # Docker + Nginx + HTTPS 脚本
├── docs/                      # 架构 / 适配器指南 / 渠道文档 / 部署手册
└── tests/                     # 154 个 pytest 用例
```

---

## 快速开始（3 步，从 0 到出字）

```bash
git clone https://github.com/yzzdiao/revgate.git
cd revgate
uv sync                                   # 一次装齐 workspace 全部依赖
cp config.example.yaml config.yaml        # 改掉 admin.token
uv run revgate-server                     # 默认读 ./config.yaml，监听 127.0.0.1:3000
uv run pytest -q                          # 154 passed
```

打开 `http://127.0.0.1:3000/admin`，输入 `admin.token`：

1. **渠道** → 新增渠道（选适配器类型自动带出配置模板）：比如填一个 DeepSeek 网页版 `userToken`，、点「我的 WorkBuddy」扫码授权登录，或在「我的豆包」粘贴豆包网页版 Cookie 绑定；
2. **令牌** → 生成 API Key（`sk-rev-...`，明文只显示一次）；
3. 把下面任意客户端的 `base_url` 指过来，开聊。

### OpenAI 客户端

```python
from openai import OpenAI

client = OpenAI(api_key="sk-rev-xxxx", base_url="http://127.0.0.1:3000/v1")
resp = client.chat.completions.create(
    model="deepseek-chat",
    messages=[{"role": "user", "content": "你好"}],
)
print(resp.choices[0].message.content)
```

### Anthropic 客户端（Claude Code / Cline 只改 base_url）

```python
import anthropic

client = anthropic.Anthropic(api_key="sk-rev-xxxx", base_url="http://127.0.0.1:3000")
msg = client.messages.create(
    model="deepseek-chat", max_tokens=512,
    system="你是助手", messages=[{"role": "user", "content": "你好"}],
)
print(msg.content[0].text)
```

`/v1/messages` 支持 `system`（字符串 / 块数组）、`temperature/top_p/max_tokens/stop_sequences`、`stream`、`tools/tool_choice`（`tool_use` ↔ `tool_calls`、`tool_result` ↔ `tool` 角色）、`thinking` 块（↔ `reasoning_content` 流式映射）及 `output_config.effort`。

### curl

```bash
curl -N http://127.0.0.1:3000/v1/chat/completions \
  -H "Authorization: Bearer sk-rev-xxxx" -H "Content-Type: application/json" \
  -d '{"model":"deepseek-chat","messages":[{"role":"user","content":"你好"}],"stream":true}'
```

---

## 多用户与控制台

- **账号体系**：打开控制台即可注册 / 登录（用户名 + 密码，Cookie 会话 30 天）；`/admin` 仍可用 `admin.token` 管理员口令进入。
- **每人独立令牌**：普通用户的 API Key 只挂在自己名下，只能管自己的令牌、日志与用量；管理员在「令牌 / 用户」页看全局。
- **每人独立上游**：普通用户在「我的 DeepSeek / 我的 WorkBuddy / 我的豆包」自助绑定账号——系统自动创建归属该用户的渠道，其他人的令牌无法路由到它。
- **登录安全**：至少带人机验证；WorkBuddy 走官方插件 OAuth 授权登录，自动续期，不用手工贴 token。

---

## 配置要点（config.yaml）

| 键 | 说明 |
|---|---|
| `server.host / port` | 监听地址；放在反代后保持 `127.0.0.1` |
| `admin.token` | 管理台密码 / `X-Admin-Token`（**务必改掉默认值**） |
| `database.url` | 默认 sqlite；可换 `postgresql+asyncpg://...` |
| `watchdog.*` | 心跳巡检开关、周期、超时、连续失败摘除阈值 |
| `gateway.first_token_timeout` | 首 token 超时秒数（默认 30，0=不限），超时切换下一候选 |
| `gateway.balance_strategy` | 同优先级内调度：`balanced`（默认，最近使用 + 在途惩罚）/ `priority`（平滑加权轮询） |
| `cache.enabled / ttl / max_items` | 响应缓存开关、TTL、容量（LRU） |
| `plugins` | 额外适配器模块 dotted path；可热重载 |

环境变量覆盖：`REVGATE_HOST`、`REVGATE_PORT`、`REVGATE_ADMIN_TOKEN`、`REVGATE_DATABASE_URL`、`REVGATE_CONFIG`、`REVGATE_BALANCE_STRATEGY`、`REVGATE_CORS_ORIGINS`。

完整配置项与渠道级字段（`priority`、`weight`、`max_concurrency`、`model_mapping`）说明见 [docs/architecture.md](docs/architecture.md) 与 `config.example.yaml`。

---

## 部署（一台自己的服务器 = 一个自己的中转站）

生产部署（Docker 构建 + 非 root + 健康检查 + Nginx HTTPS 反代 + acme 证书）完整步骤见 **[docs/deploy.md](docs/deploy.md)**，三步走：

```bash
# 服务器上：/opt/revgate 放代码 + .env（REVGATE_ADMIN_TOKEN=...）+ config.yaml + data/
cd /opt/revgate && docker compose up -d --build
docker compose ps    # 等 healthy；服务只监听 127.0.0.1:8787
```

反向代理要点（SSE 必须关缓冲，`deploy/nginx-revgate-ssl.conf` 已写好）：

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

---

## 二次开发 / 接更多账号

- 新增适配器 4 步：见 [docs/adapter-guide.md](docs/adapter-guide.md)（`web_session.py` 是复制即用的模板，`examples/custom_relay.py` 是插件示例）。
- 改完适配器不用重启：`POST /admin/api/adapters/reload` 或控制台「重载适配器」。
- 修改 `models.py` 后：`uv run alembic revision --autogenerate -m "xxx"`。
- 协议踩坑与逆向细节：`docs/deepseek-web.md`。

---

## 路线图

- ✅ **v0.1–v0.3**：OpenAI / Anthropic 双协议、渠道 / Key / 日志、失败切换、缓存、配额限速、工具调用与 thinking 映射
- ✅ **v0.4–v0.5**：逆向适配器平台内核、`deepseek-web` 网页版逆向、能力过滤、会话复用、Docker + Nginx 生产部署
- ✅ **v0.6–v0.8**：多用户账号体系、自助绑定上游、登录安全（人机验证 / 会话管理 / 令牌续期）
- ✅ **v0.8.11–v0.8.12**：腾讯 WorkBuddy 渠道（OAuth 自动续期 + 原生 tools + 指纹规避）、DeepSeek 禁言中文提示
- ✅ **v0.9.0**：豆包网页版渠道（`doubao-web` 逆向适配器：Cookie 绑定、SSE 增量、深度思考、工具调用提示词模拟）
- 🔜 后续：分布式 Postgres 配额、`/v1/responses` 协议、Prometheus 指标、按 Key 计费账单

完整变更见 [CHANGELOG.md](CHANGELOG.md)。

---

## 版权与授权

**© 2026 yzzdiao (gatsbyzz). All rights reserved.** 本项目为作者个人原创项目，源码公开仅供**阅读、学习与本地评估**；**任何使用（包括但不限于部署上线、对外提供服务、二次开发、分发、商用）均需事先获得作者书面许可**。详见 [LICENSE](LICENSE)。

- 使用本项目访问第三方服务可能违反其服务条款，存在封号/接口失效风险，请自行评估并遵守当地法律法规；`sha3_wasm_bg.wasm`、`user_token` 等凭据均由使用者自行获取，不随仓库分发；请低频、个人自用，不要用于对外售卖。

## 联系作者

- GitHub：[@yzzdiao](https://github.com/yzzdiao)
- 授权 / 合作 / 问题反馈：通过 GitHub Issue 或私信联系，请注明用途与使用范围。
