# free-one-api 拆解笔记（设计思路 / 架构 / 使用文档）

> 研究对象：`RockChinQ/free-one-api` v1.1.0（本地浅克隆 commit `cf3723d`，2026-11-21；许可证 AGPL-3.0）。
> 研究目的：对照它审视 RevGate 的偏差，把它的「设计思路 + 架构 + 使用文档组织」学过来。
> 许可边界：free-one-api 是 **AGPL-3.0**，本笔记只提炼设计/接口/行为规格，**RevGate 不得拷贝其代码**；后续实现一律按规格 clean-room 重写。

---

## 0. 一句话结论：RevGate 偏在哪

**free-one-api 的内核是「逆向库适配器平台」——所有复杂度都花在"怎么把一个个易失效的网页会话/逆向库包成标准 Chat Completions 渠道"上；而 RevGate v0.3 做成了「通用 API 网关 + DeepSeek 官方 API 适配」，把精力投到了配额、缓存、统计、迁移、权重轮询这些"正规付费 API 池"才需要的能力上。**

三个具体偏差（按严重度）：

1. **适配器合同太薄**：RevGate 的 `Adapter` 只有 `test()` / `chat()` / `supported_models()`；没有能力声明（是否支持流式/函数调用/多轮/哪条 path）、没有 `model_mapping`、没有"适配器自管多轮会话"的约定。结果：做不了真正的网页会话型逆向适配器（多轮会话状态、续写判定、重新生成、上下文上限处理都没有落点）。
2. **调度模型不同源**：RevGate 用 `priority 分层 + 权重 WRR + max_concurrency`（one-api 风格，为"正规 API Key 池"设计）；free-one-api 用 **硬过滤 + 「最近使用时间 + 在途请求数」打分**（为"网页会话渠道：别连着打同一个会话、自然错峰"设计），并且有 **channel.model_mapping**（客户端模型名 → 上游模型名）。
3. **重心偏重**：缓存、配额/RPM、用量统计、Alembic/Postgres、热重载、平滑加权轮询、管理台仪表盘——free-one-api 对这几项**零投入**。在"反代 DeepSeek"的自用场景里，它们不是核心价值，却占掉了大部分迭代预算，还让项目离"类似 free-one-api 的逆向工程"越来越远。

同时也要说清：**free-one-api 不是标杆，它有一批明显短板不能照抄**（无热路径失败切换、心跳才禁用渠道、Anthropic 路径伪流式、无迁移、Key 明文存、无配额限流、恢复任务是个空壳）。RevGate 在这些点上的现有实现更强，应当保留。

---

## 1. 它是什么（定位与体量）

- 一句话定位（README）：**「通过标准的 OpenAI API 格式访问所有的 LLM 逆向工程库」**——一个地址、一个 key、一套协议。
- 体量（实测）：
  - 后端 Python **≈5,482 行**（`free_one_api/` 全量 `wc -l`），Quart（不是 FastAPI）+ aiosqlite + PyYAML + tiktoken + 一堆逆向库依赖（revChatGPT、g4f、revTongYi、re_gpt、claude-api、bardapi、hugchat…）。
  - 管理台：**Vue 3 + Vite + Element Plus + js-cookie + js-md5 + mockjs**，只有 4 个业务组件（Home / Channel / APIKey / Log）。
  - 仓库自带一个 **Rust 子项目 `ds_web_agent/`**（axum + chromiumoxide）：驱动真实有头 Chromium 操作 `chat.deepseek.com`，作为 `ds-webagent/deepseek-web` 渠道的本地桥。— 这是 free-one-api 对「反代 DeepSeek」的正式答案。
  - 版本 `1.1.0`；许可证 AGPL-3.0；支持 9 个适配器；协议入口 4 条：`/v1/chat/completions`、`/v1/models`、`/v1/responses`、`/v1/messages`。

支持的适配器（全部是"网页版/逆向库"）：acheong08/ChatGPT、KoushikNavuluri/Claude-API、dsdanielpark/Bard-API、xtekky/gpt4free、Soulter/hugging-chat-api、xw5xr6/revTongYi、Zai-Kun/reverse-engineered-chatgpt、**ds-webagent/deepseek-web**（真浏览器）、aeliusai/aelius-web（接口同款反代，无浏览器）。

---

## 2. 设计思路：它真正坚持的 7 条

### 2.1 领域模型只有三个词：Channel / API Key / Adapter
`design/Features.md` 写得很直白：

- 渠道 ↔ 适配器一对一；适配器 ↔ 模型一对多；
- key 与模型一对多（设计稿写了"由程序检查 model 是否该 key 可用"，代码尚未实现，只做了鉴权）；
- **key 即用户，无账户系统**；没有配额、套餐、计费、组织。

### 2.2 适配器 = 逆向库的薄壳，且带「能力声明」
`free_one_api/models/adapter/llm.py` 的 `LLMLibAdapter` 抽象合同（这是它最值得学的部分）：

| 成员 | 作用 |
|---|---|
| `name()` | 适配器唯一名，建议用逆向库 GitHub 路径（如 `acheong08/ChatGPT`、`ds-webagent/deepseek-web`） |
| `description()` | 管理台展示说明 |
| `config_comment()` | **配置注释**，管理台直接显示给用户看（"该怎么填 Config"） |
| `supported_models()` | 该逆向库认的模型名 |
| `supports_model(model)` | 默认为 `model in supported_models()`；**有兜底模型的适配器可覆盖为放行任意模型名**（否则选渠道阶段就 404） |
| `function_call_supported()` | 是否支持工具调用 |
| `stream_mode_supported()` | 是否支持流式 |
| `multi_round_supported()` | 是否支持多轮 |
| `supported_path()` | 该适配器服务哪条 OpenAI 路径（默认 `/v1/chat/completions`） |
| `test() -> (ok, msg)` | 心跳/手动测试（探活，不真发对话） |
| `query(req) -> AsyncGenerator[Response]` | 核心：把内部 `Request` 变成 `Response` 流；不支持流式就 yield 一次 |

关键点：**能力声明是给"选渠道"用的硬/软过滤依据**（见 2.5），不是装饰性 metadata。

### 2.3 渠道 = 适配器实例 + config + model_mapping + enabled + latency
`entities/channel.py`：Channel 只存这些字段，另带仅内存态的 `fail_count`、`latency`、`eval`（记录列表）。
**`model_mapping` 在选完渠道之后改写 `req.model`**（`impls/forward/mgr.py`）：客户端可以写 `gpt-4o`，映射到上游的 `deepseek-chat`；`/v1/models` 汇总「已启用渠道的 `model_mapping` 键 + `adapter.supported_models()`」。

### 2.4 内部合同极小，只忠于 Chat Completions
- 输入 `entities/request.py`：`model / messages / functions / stream / tools / tool_choice`。
- 输出 `entities/response.py`：`id / finish_reason(NULL·STOP·LENGTH·FUNCTION_CALL) / normal_message / function_call(function_name, arguments, id)`。
- **没有 reasoning/thinking 字段**（这是它的局限，RevGate 不用对齐）。适配器一律只跟 Chat Completions 讲话；Anthropic `/v1/messages` 与 OpenAI `/v1/responses` 都由 `impls/forward/protocol.py` 的**纯函数**翻译成内部 `Request`，再把聚合结果转回对应协议——协议翻译不进适配器。

### 2.5 选渠道 = 硬过滤 + 软打分（`impls/channel/mgr.py` + `impls/channel/eval.py`）
硬过滤（不满足直接排除）：
1. `enabled` 为 true；
2. `adapter.supported_path() == path`（Anthropic/Responses 在选渠道前统一归一化成 `/v1/chat/completions`）；
3. `model in channel.model_mapping` **或** `adapter.supports_model(model)`。
   全被排除 → 404 `channel_not_found`，错误体带 `param: "model=xxx"`。

软打分（`ChannelEvaluation.evaluate()`，分高者胜，同分随机）：
```
score = floor(lastUseTime / 5) * 5 - using_amount * 5
```
- `lastUseTime`：距最近一次使用的秒数（没有记录时 = `now - init_time`，新渠道天然高分）；
- `using_amount`：当前在途（未 commit）请求数，若最近一条记录还在进行中则 `lastUseTime = 0`；
- 意图：**把请求导向"最近没被用 + 当前空闲"的渠道** → 等价于自然轮转 + 最少连接近似，不需要配权重；延迟/成功率那些指标在代码里是注释掉的，没用上。
- 排序后把候选及分数打进日志（`Scores: [...]`，`DUMP_SCORE_RECORDS` 环境变量开关）。

### 2.6 多轮会话状态归适配器管（这是逆向适配器的真正难点）
- `aelius.py`（675 行，全仓最大适配器）：内存维护「网页对话索引」`max_cached_chats=8`；判定沿用同一网页对话的条件是 ①首条 user 消息一致 ②客户端回放的上一轮 assistant 正是它上一轮返回的答复；满足则只发最后一条 user，否则把整理后的完整历史打成一条新对话；上一轮提交但没拿到答复 → 调站点「重新生成」而不是重发；上下文满 → 新开对话；错误码自成一表（`aelius_rate_limited` / `aelius_auth_expired` / `aelius_context_full` …）。
- `ds_web_agent.py` + `ds_web_agent/`（Rust）：真实浏览器 + 持久化 `browser-profile` 登录态 + 网页对话复用 + **首轮注入强提示词要求模型只输出 JSON（`tool_call` / `final`）** 来实现工具调用代理 + 上下文接近上限自动总结再开新对话 + 所有 DOM 选择器集中在 `config.toml [selectors]`（DeepSeek 改版只改配置不改代码）。对外三个模型 ID 对应网页「联网搜索 / 深度思考」开关组合：`ds-web-search`、`ds-web-think`、`ds-web-search-think`。
- 共同点：**网关核心不存会话；会话、续写、重生成、摘要全部是适配器内部实现**。网关只负责选渠道、拼协议、记日志。

### 2.7 失败与健康：远离热路径，靠心跳「禁用」
- 请求失败 → 直接返回错误体（`ForwardManager` 不重试、不切渠道）。
- 看门狗（`impls/watchdog/`）是 task 框架：`HeartBeatTask` 每 `interval`（默认 1800s）对每个启用渠道 `adapter.test()`，单次 `timeout`（默认 300s），每个渠道随机错峰 0–30s；`fail_count >= fail_limit`（默认 3）→ **`disable_channel` 写库（enabled=false）**，要人到管理台手动重新启用。
- 成功一次 `fail_count` 清零并记录延迟（README/FAQ 提到旧版有个"成功也 +1"的 bug 刚修）。
- `ChannelRecoveryTask` 目前是**空文件（只有类声明）**——自动恢复没做。

### 2.8 配置与运维：极名单文件
- `data/config.yaml` 首次启动自动生成并补全缺省（`cfgutil.complete_config`）；无环境变量覆盖。
- 段：`database(sqlite) / router(port, token) / watchdog.heartbeat / logging / random_ad / web.frontend_path / adapters.<适配器名>`。
- `adapters.<name>` 通过 `setattr` 覆盖适配器**类属性**当全局默认；渠道自己的 `config` 优先（`_setting`：渠道 config → 类属性 → 内置 DEFAULTS）。适配器**每次请求现取配置**，管理台改完保存即生效。
- 日志：Python logging 双写（终端 + `SQLiteHandler` 写 `logs` 文本表）；`/api/log/list` 分页看文本。
- 管理鉴权：`router.token` 的 **md5** 当 Bearer token（`/api/*` 与前端登录都用它）。

---

## 3. 架构

### 3.1 分层与目录

```
free_one_api/
├── entities/                 # 纯数据实体：channel / apikey / request / response / exceptions
├── models/                   # 抽象接口（ABC）：adapter / channel(含 evaluation) / key / forward / watchdog / database / router
├── impls/                    # 具体实现
│   ├── adapter/              # 9 个逆向适配器（aelius 675 行、ds_web_agent 295 行…）
│   ├── channel/              # mgr(筛选+打分调度) + eval(评分公式)
│   ├── forward/              # mgr(选渠道/聚合/流式输出/日志) + protocol(Anthropic & Responses 纯函数翻译)
│   ├── router/               # 三组路由：forward(/v1/*)、api(/api/*)、web(管理页静态)
│   ├── watchdog/             # wd(task 调度) + tasks/heartbeat(唯一实现)
│   ├── database/sqlite.py    # sqlite 实现
│   ├── key/  log.py  cfg.py  app.py
├── common/                   # crypto(md5) / key(sk-生成) / randomad / version
web/                          # Vue3 管理台（4 个组件）
ds_web_agent/                 # Rust: axum HTTP + AgentLoop + chromiumoxide 浏览器桥（DeepSeek 网页版）
docs/zh-CN/  design/          # 用户手册（Setup/Usage/Adapters/DSWebAgent/Config/FAQ）+ 设计稿
```

分层气质：`models/` 全是 ABC，`impls/` 一一对应实现，实体裸类无 ORM；整套后端 5.5k 行，`main.py` 30 行。

### 3.2 一次请求的链路

```
客户端 (OpenAI / Anthropic / Responses 任一协议)
  │ Bearer key 或 x-api-key
  ▼
 router/forward.py  ── 鉴权：token 是否在 key 列表里
  │  /v1/chat/completions        → 直接构造 Request
  │  /v1/messages, /v1/responses → protocol.parse_xxx_request() 纯函数转成 Request
  ▼
 ForwardManager.query(path 归一化为 /v1/chat/completions, req)
  │ 1) chanmgr.select_channel(): 硬过滤(enabled/path/model) → evaluate() 打分 → 取最高（同分随机）
  │ 2) model_mapping 命中则改写 req.model
  │ 3) 生成 resp_id（渠道 id + 适配器名 5 字符 + 21 位随机）；打一行 info 日志
  │ 4) 按协议/流式分派：
  │    ├─ OpenAI 流式     → 逐条 adapter.query(req) 的 Response 转 chat.completion.chunk 直接 yield（真流式）
  │    ├─ OpenAI 非流式   → 循环收完拼 chat.completion（tiktoken 算 usage）
  │    └─ Anthropic/Responses → _collect() 全部收完 → protocol 生成完整 JSON 或整段 SSE 事件（伪流式）
  ▼
 ChannelEvaluation.Record.commit()（记 start/end/latency/长度/成功失败，供下一轮打分）
```

### 3.3 适配器接口合同（clean-room 重写时的行为规格）

```python
class Adapter:
    name: str                      # 唯一名（推荐 GitHub 路径风格）
    description: str
    supported_models() -> list[str]
    supports_model(model) -> bool  # 默认严格成员；可覆盖放行任意名
    function_call_supported() -> bool
    stream_mode_supported() -> bool
    multi_round_supported() -> bool
    supported_path() -> str        # 默认 "/v1/chat/completions"
    config_comment() -> str        # 给管理台显示"Config 该怎么填"
    config: dict                   # 渠道配置
    async test() -> (bool, str)    # 探活，不真发对话
    async query(req: Request) -> AsyncGenerator[Response]
```

- 适配器**只管"一次请求 → 一段 Response 流"**，多轮状态/会话/缓存可以放适配器自己身上（实例在 Channel 上存活，配置热更新用 `preserve_runtime_vars` 保留 `fail_count`/`eval` 等运行时状态）。
- 失败抛 `QueryHandlingError(status_code, code, message, type, param)`，错误体直接面向 OpenAI 客户端规范。
- 工具调用只有"一个 `function_call`、arguments 是 dict"——`message.tool_calls` 由协议层包 `[{id, type, function}]` 生成（DS_WebAgent 一次只承载一个工具调用，所以内部结构就按单个设计）。

### 3.4 看门狗与日志

- `WatchDog` 只是把 `tasks[].loop()` 一起 `asyncio.gather`；`HeartBeatTask.trigger()`：遍历启用渠道 → 每个随机睡 0–30s → `chan.heartbeat(timeout)` → 达阈值 `disable_channel(id)` + `fail_count=0` → `update_channel` 落库。
- `log.SQLiteHandler`：所有 `logging` 记录（INFO 级）写 `logs` 文本表，终端彩色输出只给人看。

### 3.5 DS_WebAgent（Rust）——它的「反代 DeepSeek」方案

```
HTTP(axum:9178) ── AgentLoop ── ConversationAdapter ── BrowserAdapter(chromiumoxide) ── 真实有头 Chromium
      │              ├─ PromptBuilder（首轮强提示词 + JSON 协议 tool_call/final）
      │              ├─ json_parser（代码块/大括号截取）
      │              └─ ToolRegistry（白名单/超时/参数校验/本地执行）
      └─ Store（SQLite + JSONL，用量统计 + 相对官方 API 的省钱折算）
```
- 登录：noVNC 里人工登一次，`browser-profile` 持久化；`/health` 的 `ready` 决定心跳是否通过。
- 上下文满：先让当前对话总结 → 新开对话 + 重注强提示词 + 摘要。
- 选择器全部配置化（`[selectors]`，支持 `text=按钮文字`）；改版只改配置。
- 工具调用流程与前文一致：模型输出 `tool_call` JSON → 桥在本地执行 → 结果回填同一对话 → 继续到 `final`。

---

## 4. 使用文档要点（它怎么教人用）

它的文档结构本身就是可借鉴的产品设计（`docs/zh-CN/`）：

| 页面 | 内容抓手 |
|---|---|
| README（3 分钟上手） | 一条 `docker run` → 打开 3000 → 建渠道 + Key → 一条 curl；核心能力 6 条；**合规声明**（只走网页正常 UI，不逆向私有接口/不绕验证码/不伪造指纹） |
| Setup | 环境要求表 → Docker 三种 → 手动部署 + systemd 单元 → 反代 Nginx/Caddy（强调 `proxy_buffering off`）→ 安全建议 → 升级 → 排错表 |
| Usage | **链路一句话**：渠道提供能力，Key 授权访问，客户端用 OpenAI 协议调用；建渠道字段表（名称/适配器/Config/模型映射）→ 建 Key → 客户端 SDK 示例 → 工具调用 4 步 → 查日志 → 备份 |
| Adapters | **每个适配器一节**：配置方式（步骤 + JSON 示例）、字段说明表、模型名表、已知限制、错误码表（aelius 14 个错误码逐一列出） |
| DSWebAgent | 单独一篇讲外部桥：部署、noVNC 登录、配置表、三个模型 ID 的开关组合表、工具调用、配置热生效、已知限制 |
| Config | `data/config.yaml` 全字段逐段解释 + 每段的人话用途与坑（如 `router.token` 泄漏风险、watchdog fail_limit 语义） |
| FAQ | 按「部署与运行 / 渠道与请求 / DS_WebAgent / 合规」分区，全部是真实用户问题的问答句式 |

写法套路（值得照搬到 RevGate 文档）：
1. **先给可复制的命令，再解释**；
2. 每个适配器/渠道类型配**字段表 + 模型名表 + 错误码表 + 已知限制**；
3. FAQ 用"报错原文 → 原因 → 怎么办"三件套；
4. 排错结论直接给判断依据（如"官方 `param: model=xxx` 就是模型名没被渠道接受，去 model_mapping 里映射"）。

---

## 5. 该学 / 不该学 / 不能抄

| 分类 | 条目 | 说明 |
|---|---|---|
| **该学** | 适配器能力声明（4 个 bool + supported_path + config_comment） | 选渠道的依据要来自适配器自述，不是网关猜 |
| | `model_mapping` | 客户端模型名与上游名解耦；`/v1/models` 由渠道动态汇总 |
| | 「最近使用 + 在途请求数」打分调度 | 对网页会话型渠道比权重轮询更贴合；可作为可选策略并存 |
| | 会话状态归适配器 + 会话模板 | 这是逆向适配器的核心复用资产；需沉淀出骨架（会话索引/续写判定/regenerate/上下文处理） |
| | 适配器文档模板（配置/字段/模型/限制/错误码） | 直接提升可用性 |
| | 选择器/站点常量配置化（DS_WebAgent 的 `[selectors]`） | 抗改版 |
| | 合规声明写在显眼处 | 法务姿态与用户预期管理 |
| **不该学** | 无热路径失败切换（选到坏渠道直接报错） | RevGate 的首 token 前 failover 更强，保留 |
| | 心跳才禁用 + 恢复任务是空壳 | RevGate 的 `healthy=false` 自动摘除 + PATCH 复位够用；可再学"管理台一键启用"的显式语义 |
| | Anthropic / Responses 伪流式（先 collect 再吐 SSE） | RevGate 已是真流式状态机，别退回去 |
| | 无 DB 迁移、Key 明文存 | RevGate 的 Alembic + sha256 更对 |
| | 无配额/限流 | 自用无妨，对外要；RevGate 已有，降级为可选即可，别删 |
| | key-model 绑定只在设计稿里（没实现） | 我们可顺手补齐真实现 |
| **不能抄** | 任何代码/文案 | **AGPL-3.0**，通过网络提供服务即触发传染；只按本笔记的接口与行为规格 clean-room 重写 |

---

## 6. RevGate v0.3 逐项对照

| 维度 | free-one-api v1.1.0 | RevGate v0.3.0 | 判定 |
|---|---|---|---|
| 定位 | 逆向库适配器平台（网页会话为主） | 通用 OpenAI/Anthropic 网关（配额/缓存/统计齐全） | **偏** |
| 适配器合同 | 能力声明 4 bool + supported_path + supports_model 可覆盖 + config_comment | 仅 `test/chat/supported_models/config_template/config_hint` | **缺（P0）** |
| 多轮会话归属 | 适配器内部（会话索引/续写/regenerate/摘要） | 适配器无状态、每次新建；无会话约定；web-session 只是单请求模板 | **缺（P0）** |
| 渠道 `model_mapping` | 有（选中后改写 req.model；/v1/models 汇总） | 无（客户端模型名必须等于上游名） | **缺（P0）** |
| 渠道选择 | 硬过滤 + `lastUseTime - using*5` 打分，同分随机 | `priority` 分层 + 平滑 WRR（weight）+ `max_concurrency` 跳过 | 偏（策略不同；priority 可留作硬分组） |
| 失败处理 | 不切换，靠心跳 disable 落库（需手动启） | 首 token 前 failover + fail_limit 置 `healthy=false` + 首 token 超时 + 心跳 | **更强（保留）** |
| 协议 | Chat Completions + Responses + Anthropic（后两者聚合后伪流式） | Chat Completions（真流式）+ Anthropic（真流式状态机，含 tools/thinking） | **更强（保留）**；`/v1/responses` 缺（P2）|
| thinking/推理 | 内部无字段，Anthropic 请求里 thinking 块被丢弃 | `reasoning` 字段 + thinking ↔ reasoning_content 双向映射 | **RevGate 独有（保留）** |
| 逆向适配器资产 | 9 个真实适配器 + Rust 浏览器桥 | `openai-compat` + `deepseek`(官方 API) + `web-session` 模板(空壳) + `mock-echo` | **缺（P0）** |
| 对 DeepSeek 的支持 | 网页版：DS_WebAgent 真浏览器；官方 API：不在它的覆盖叙事里（建议用 one-api） | **仅 DeepSeek 官方 API**（api.deepseek.com） | **若"反代 DeepSeek"指网页版 → 打偏（P0）** |
| Key 管理 | 明文存、只鉴权、无配额/模型限制 | sha256、quota_tokens、rpm_limit、模型不受限 | 更强（保留，建议把 quota/rpm 默认置 0=不限） |
| 缓存 / 用量统计 / 迁移 / 热重载 | 无 / 无 / 无 / 无 | 全有 | RevGate 偏重项：保留但降级为可选 |
| 管理台 | Vue3 + Element Plus，4 个视图（渠道/Key/日志/首页） | 单文件原生 JS，含仪表盘/用量图表 | 取向不同，不算偏；补渠表达表单（model_mapping）即可 |
| 管理 API | `/api/channel/*`、`/api/adapter/list`、`/api/key/*`、`/api/log/*`，统一 `{code,message,data}` | `/admin/api/{channels,keys,logs,stats,overview,adapters,adapters/reload}` | 结构等价；缺「适配器详情/配置注释」端点（P1） |
| 文档 | 用户手册型（每适配器配置步骤、字段表、错误码表、FAQ） | 工程交付型（README/CHANGELOG/architecture/adapter-guide/deepseek） | **需要补手册与 FAQ（P1）** |

---

## 7. 纠偏：两条路，推荐 A

### 路径 A（推荐）：回归「逆向适配器平台」内核，保留已打好的技术底子

- **不推倒重来**：failover、真流式、Anthropic 翻译、Alembic、测试体系、管理台都保留，它们是 free-one-api 没有的优势。
- **P0（v0.4 核心，对齐它的骨架）**
  1. **适配器能力声明**：`Adapter` 增加 `function_call_supported / stream_mode_supported / multi_round_supported / supported_path()` + `supports_model()` 可覆盖 + `config_comment()`；渠道选择按能力过滤（如请求带 `tools` 时只选 `function_call_supported=True` 的渠道）。
  2. **渠道 `model_mapping`**：DB 加字段（Alembic 迁移 `0002`），管理 API/管理台可编辑；选渠道匹配「mapping 键 ∪ supported_models」；选中后改写请求模型；`/v1/models` 改为汇总 mapping 键 + supported_models（替代现在只看渠道 models 的写法）。
  3. **调度对齐**：新增 `balanced` 策略（`last_used_at` + 在途请求数惩罚，5 秒量化），默认用于逆向/网页会话渠道；`priority + weight` 保留给官方 API 多渠道池（`gateway.balance_strategy: balanced | priority`）。
  4. **会话型适配器骨架**：把 `web-session` 从"单请求转发模板"升级为「多轮会话适配器模板」：内存会话索引（LRU）、续写判定、regenerate、流式/聚合、上下文上限、错误码规范、配置热读取。附一份**会话型适配器开发指南**。
  5. **一个真实可跑的 DeepSeek 渠道**：确认走哪条（见下）。
- **P1**
  - 管理台渠道表单加 `model_mapping`、能力标签展示；`GET /admin/api/adapters/{type}` 返回配置说明（对齐 `config_comment`）。
  - Key 级模型白名单 `allowed_models`（free-one-api 设计稿写了没做）。
  - 文档补《用户手册》结构：渠道字段表、每适配器一节（配置步骤/字段表/模型名表/已知限制/错误码表）、FAQ（排错三件套）。
- **P2（再往后）**
  - `/v1/responses` 协议翻译（纯函数，不动适配器）。
  - 把 cache / quota / rpm / stats 统一标注为「可选能力」，`config.example.yaml` 默认关闭或保持 0=不限，避免继续占用主线注意力。
  - 不再新增"商业网关"类功能（计费账单、分布式 RPM 等无限期后置）。

### 路径 B：明确只做「DeepSeek 官方 API 反代网关」

- 砍掉逆向模板/网页会话/适配器能力声明，聚焦：多 Key 池、model_mapping、Anthropic 兼容（Claude Code）、用量与缓存。
- 代价：与最初「根据 free_one_api 自己创一个类似的逆向工程」目标不一致；free-one-api 只是参考，不是蓝本。v0.2/v0.3 大部分工作都对，只需补 model_mapping 与文档。
- 适用条件：你说的"反代 DeepSeek"**只是**指 `api.deepseek.com` 官方付费 API，且不再需要网页版/免费逆向渠道。

### 推荐

**选 A。** 理由：用户最初的原始诉求是"类似 free-one-api 的逆向工程"，RevGate 的技术底子（failover、真流式、Anthropic+thinking、迁移、测试）比 free-one-api 稳，只要补上它缺的 4 个骨架（能力声明、model_mapping、打分调度、会话适配器模板）+ 1 个真实逆向渠道，就同时具备两边优点；而如果选 B，前面 v0.1–v0.3 里大量投入（缓存/配额/统计/迁移）是合理投资，但项目就不再是"free-one-api 的替代品"。

**推荐失效条件**：如果你明确只要反代 DeepSeek 官方 API 自用、且不打算做任何网页版/逆向渠道，那么选 B 更省事，A 里的会话模板和打分调度就是过度设计。

---

## 8. 待确认的一个关键问题（决定 P0 第 5 项怎么做）

你说的「主要用途用来反代 DeepSeek」指哪一种？

1. **DeepSeek 官方 API（api.deepseek.com，付费 Key）**：v0.3 做的基本对；v0.4 只需按 A 的 P0-1/2/3 + 文档补齐（约 1 天量级），不需要浏览器桥。
2. **DeepSeek 网页版（chat.deepseek.com，免费，靠浏览器/登录态）**：这才是 free-one-api 的 `ds-webagent/deepseek-web` 做的事，也是它「逆向工程」招牌所在。需要：一个会话型适配器（登录 Cookie/浏览器 profile + 会话复用 + 流式解析），或者学 DS_WebAgent 走「真实浏览器桥」子进程。工作量与维护成本高一个量级，且需自担站点条款与封号风险（free-one-api 的合规口径是"只走网页正常 UI，不逆向私有接口、不绕验证码/风控"，建议沿用）。
3. **两者都要**：把 DeepSeek 做成两条渠道（`deepseek-api` 已有 + `deepseek-web` 新增），按优先级/成本路由或由调用方按模型名选择。

---

## 附：证据索引（clone 位置 `/home/user/Doubao/chats/38462624666705410/.foa_study/free-one-api/`）

- 设计稿：`design/Features.md`、`design/API.md`
- 适配器抽象：`free_one_api/models/adapter/llm.py`、`free_one_api/models/adapter/__init__.py`
- 实体：`free_one_api/entities/{channel,apikey,request,response,exceptions}.py`
- 调度与评分：`free_one_api/impls/channel/mgr.py`（`select_channel`）、`free_one_api/impls/channel/eval.py`、`free_one_api/models/channel/evaluation.py`
- 转发与协议：`free_one_api/impls/forward/mgr.py`、`free_one_api/impls/forward/protocol.py`、`free_one_api/impls/router/forward.py`
- 管理 API：`free_one_api/impls/router/api.py`、`free_one_api/impls/router/web.py`
- 心跳：`free_one_api/impls/watchdog/tasks/heartbeat.py`、`free_one_api/impls/watchdog/tasks/recovery.py`（空）
- 应用装配/配置：`free_one_api/impls/app.py`、`free_one_api/impls/cfg.py`
- 适配器样例：`free_one_api/impls/adapter/aelius.py`（675 行，会话索引/错误码）、`ds_web_agent.py` + `ds_web_agent/README.md`
- 用户手册：`docs/zh-CN/{README,Setup,Usage,Adapters,DSWebAgent,Config,FAQ}.md`