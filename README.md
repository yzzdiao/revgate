# RevGate

自研的 LLM 网关（OpenAI 兼容入口 + 可插拔适配器）：把多个上游（OpenAI 兼容服务、网页会话型逆向接口……）统一成标准 `OpenAI /v1/chat/completions`，自带渠道管理、API Key、失败切换、心跳巡检、请求日志和管理台。

- 定位上对标 [RockChinQ/free-one-api](https://github.com/RockChinQ/free-one-api)，但是 **clean-room 重写**，不复制其任何代码：free-one-api 是 AGPL-3.0（对外提供服务即触发传染），本项目用 MIT，方便你长期迭代、闭源、商用。
- 技术栈：Python 3.12 + FastAPI + SQLAlchemy 2（async sqlite）+ uv workspace + pytest。
- 当前版本 v0.1.0，25 个测试全绿，已用真实进程冒烟验证过非流式/流式链路。

## 和 free-one-api 的差异

| 能力 | free-one-api | RevGate v0.1 |
|---|---|---|
| 许可证 | AGPL-3.0 | **MIT**（可闭源商用） |
| Web 框架 | Quart | FastAPI |
| 适配器扩展 | 直接改源码 | `@register_adapter` + `plugins:` dotted path，第三方包即可加适配器 |
| 失败切换 | 只有心跳自动禁用 | **请求热路径失败自动切换下一个候选渠道** + 心跳巡检双保险 |
| 负载均衡 | 有 | 同优先级 round-robin，priority 分层主备 |
| 存储 | 单文件 sqlite | SQLAlchemy 2 async，换 Postgres 只改 `database.url` |
| 管理台 | Vue 前端需构建 | 单文件原生 HTML，无需构建，由 `/admin` 直接托管 |
| 流式协议 | OpenAI SSE | OpenAI SSE；同时兼容 Anthropic `x-api-key` 鉴权头 |
| 管理鉴权 | 口令 md5 | `X-Admin-Token` 常量时间比较 + 可环境变量注入 |

## 架构

```
客户端(OpenAI SDK / curl)
        │  Authorization: Bearer sk-rev-...
        ▼
┌────────────────────────────── revgate-server ──────────────────────────────┐
│  /v1/chat/completions ──► GatewayService.chat_stream()                     │
│        │                      │ 1) 鉴权(sha256 key_hash)                   │
│        │                      │ 2) Balancer.candidates(model) 选渠道        │
│        │                      │ 3) 逐个尝试：Adapter.chat(req) → Delta...   │
│        │                      │    首个 Delta 前失败 → 换下一个候选继续      │
│        │                      │    首个 Delta 后失败 → 无法无感切换，终止    │
│        │                      │ 4) 成功/失败回写 healthy、写 RequestLog     │
│        ▼                                                                   │
│  SSE 帧(chat.completion.chunk) / 完整 chat.completion JSON                 │
│                                                                            │
│  Watchdog 后台任务：定时 adapter.test()，连续失败 fail_limit 次 → healthy=false│
│  /admin/api/* 管理 API + /admin 单页管理台                                 │
└────────────────────────────────────────────────────────────────────────────┘
        │ build_adapter(channel) = config.yaml.adapters[type] + channel.config
        ▼
  Adapter 实例（openai-compat / web-session / mock-echo / 你自己注册的）
        │ httpx 调上游
        ▼
  上游渠道（DeepSeek 官方 / one-api / 中转站 / 抓包逆向的网页接口）
```

### 目录结构（uv workspace，根虚拟环境统一管理）

```
revgate/
├── pyproject.toml                 # workspace 根：members + dev 依赖 + pytest 配置
├── uv.lock
├── config.example.yaml            # 配置模板
├── Dockerfile / docker-compose.yml
├── packages/
│   ├── revgate-core/              # 领域核心，无 HTTP 框架依赖，可被 worker/CLI 复用
│   │   └── src/revgate_core/
│   │       ├── config.py          # AppConfig（pydantic）+ yaml 加载 + 环境变量覆盖
│   │       ├── adapter.py         # Adapter 抽象、ChatRequest/Delta、注册表、插件加载
│   │       ├── models.py          # ORM：Channel / ApiKey / RequestLog
│   │       ├── db.py              # async engine/session
│   │       ├── balancer.py        # 候选渠道筛选 + priority 分层 + 同优先级轮询
│   │       ├── service.py         # 鉴权、转发、失败切换、状态回写、日志
│   │       ├── watchdog.py        # 心跳巡检
│   │       └── security.py        # key 生成/哈希/掩码、常量时间比较
│   └── revgate-adapters/          # 内置适配器包
│       └── src/revgate_adapters/
│           ├── openai_compat.py   # 正规渠道：任意 OpenAI 兼容上游直通
│           ├── web_session.py     # 网页会话型逆向适配器「模板」（复制改造成具体站点）
│           └── mock_echo.py       # 本地回显，联调/测试用
├── apps/
│   └── revgate-server/
│       └── src/revgate_server/
│           ├── app.py             # create_app 工厂 + lifespan（启动 watchdog）
│           ├── routes_openai.py   # /v1/models、/v1/chat/completions
│           ├── routes_admin.py    # /admin/api/*
│           ├── schemas.py
│           └── static/admin.html  # 单文件管理台（原生 JS，无构建）
├── examples/custom_relay.py       # 自定义插件适配器示例
├── docs/
│   ├── architecture.md            # 数据流、失败语义、表结构、设计取舍
│   └── adapter-guide.md           # 适配器开发指南（写逆向适配器前必读）
└── tests/                         # 25 个测试，覆盖核心逻辑/API/适配器
```

## 快速开始

```bash
cd revgate
uv sync                                   # 一次装齐 workspace 全部依赖

cp config.example.yaml config.yaml        # 改掉 admin.token
uv run revgate-server                     # 默认读 ./config.yaml，监听 127.0.0.1:3000

# 开发调试（改代码自动重载）
uv run revgate-server --reload

# 跑测试
uv run pytest -q
```

打开 `http://127.0.0.1:3000/admin` 输入 `admin.token` 进入管理台：

1. **渠道** → 新增渠道：`名称` + `适配器类型`（下拉会带出配置模板）+ `配置 JSON`（填 `base_url` / `api_key` / `models`）
2. **令牌** → 生成 API Key（明文只显示一次）
3. 用 OpenAI SDK 即可调用：

```python
from openai import OpenAI

client = OpenAI(
    api_key="sk-rev-xxxxxxxx",           # 管理台生成
    base_url="http://127.0.0.1:3000/v1",
)
resp = client.chat.completions.create(
    model="deepseek-chat",
    messages=[{"role": "user", "content": "你好"}],
)
print(resp.choices[0].message.content)

# 流式
for chunk in client.chat.completions.create(
    model="deepseek-chat",
    messages=[{"role": "user", "content": "你好"}],
    stream=True,
):
    if chunk.choices and chunk.choices[0].delta.content:
        print(chunk.choices[0].delta.content, end="")
```

或 curl：

```bash
curl -N http://127.0.0.1:3000/v1/chat/completions \
  -H "Authorization: Bearer sk-rev-xxxx" \
  -H "Content-Type: application/json" \
  -d '{"model":"deepseek-chat","messages":[{"role":"user","content":"你好"}],"stream":true}'
```

## 配置（config.yaml）

| 键 | 说明 |
|---|---|
| `server.host / port` | 监听地址；裸机放在反代后面保持 `127.0.0.1` |
| `admin.token` | 管理台密码 / `X-Admin-Token`。**务必改掉默认值** |
| `database.url` | `sqlite+aiosqlite:///./data/revgate.db`；`data/` 必须挂卷持久化 |
| `watchdog.enabled/interval/timeout/fail_limit` | 心跳巡检开关、周期（秒）、单渠道超时、连续失败摘除阈值 |
| `plugins` | 额外适配器模块 dotted path 列表 |
| `adapters.<type>` | 每个适配器类型的全局默认配置，渠道自身 config 覆盖它 |

环境变量覆盖：`REVGATE_HOST`、`REVGATE_PORT`、`REVGATE_ADMIN_TOKEN`、`REVGATE_DATABASE_URL`、`REVGATE_CONFIG`（配置文件路径）。

## 部署

**Docker（推荐，和现有 survey-mini 同机部署互不影响）**

```bash
docker compose up -d --build      # 数据在 ./data，配置挂 ./config.yaml
```

**本地打包镜像上传**（不走 CI，符合你的习惯）

```bash
docker build -t revgate:0.1.0 .
docker save revgate:0.1.0 | gzip > revgate-0.1.0.tar.gz
# 传到服务器后：docker load < revgate-0.1.0.tar.gz && docker compose up -d --no-build
```

> 注：本文档编写环境没有 Docker，`Dockerfile` / `docker-compose.yml` 未实际 build 验证（**未验证**），首次部署请先本地 build 一次确认。

**反向代理要点（Nginx / Caddy）**：SSE 流式必须关闭缓冲，否则前端会卡到结束才一次性出来。

```nginx
location /revgate/ {
    proxy_pass http://127.0.0.1:3000/;
    proxy_http_version 1.1;
    proxy_buffering off;          # SSE 必须
    proxy_cache off;
    proxy_read_timeout 600s;
}
```

（代码已带 `X-Accel-Buffering: no` 响应头，Nginx 会识别。）

## 二次开发

新增一个适配器只需要 4 步（详见 `docs/adapter-guide.md`）：

1. 在 `packages/revgate-adapters/src/revgate_adapters/` 新建 `<站点>.py`，或单独建插件包/目录
2. 继承 `Adapter`，设置 `type_name / description / config_template`
3. 实现 `async def test()` 和 `async def chat(req)`（异步生成器，yield `Delta`）
4. 用 `@register_adapter` 装饰；放在包外时在 `config.yaml` 的 `plugins` 里加模块路径

`examples/custom_relay.py` 是继承 `openai-compat` 改一改就成的示例（加自定义鉴权头/请求路径）。

## 路线图

- **v0.1（当前）**：OpenAI 兼容接口（流式/非流式）、渠道/Key/日志、失败切换、心跳巡检、管理台、内置 3 个适配器
- **v0.2**：Anthropic `/v1/messages` 兼容层（Claude Code / Cline 直连）；响应缓存（同请求短时幂等）；渠道并发上限
- **v0.3**：用量统计（tokens/日、按 Key/渠道聚合）、配额与速率限制；Alembic 迁移 + Postgres 支持
- **v0.4**：管理台升级（渠道 config 表单化、日志筛选、图表）；适配器热加载（不重启进程）
- **v0.5**：多节点部署（共享 Postgres）与渠道级权重

## 合规与边界

- 本项目代码为原创 clean-room 实现，MIT 协议；**不含任何针对具体站点的逆向绕过代码**——`web-session` 只是通用模板，具体的私有接口要你自己抓包后填。
- 用逆向适配器访问第三方服务可能违反该服务条款、存在封号/接口失效风险，请自行评估、自用为主，不要在对外收费产品里把 SLA 押在逆向渠道上（对外商业化建议走 `openai-compat` 接正规/中转渠道）。
- 管理端默认口令必须改；建议反代加 IP 白名单或仅内网访问 `/admin`。
