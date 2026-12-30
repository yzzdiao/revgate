# DeepSeek 双通道：网页版逆向（B，主）+ 官方 API（A，辅）

RevGate 对 DeepSeek 的两条通道：

| 通道 | 适配器 | 鉴权 | 特点 | 定位 |
|---|---|---|---|---|
| **B：网页版逆向** | `deepseek-web` | 浏览器 `userToken` + 本地解 `DeepSeekHashV1` PoW | 复用 chat.deepseek.com 的网页会话，支持「深度思考 / 联网搜索 / 专家模式」开关组合，消耗的是网页账号额度 | **主** |
| **A：官方 API** | `deepseek` | `api_key`（`sk-...`） | 稳定、支持 OpenAI function calling / thinking / 1M 上下文 | **辅**（工具调用、网页通道不可用时兜底） |

推荐的「B 为主、A 为辅」部署方式：**两个渠道用同一个优先级体系 + 同一个客户端模型名**（靠 `channel.model_mapping` 把 `deepseek-chat` 映射到各自的上游模型名）。

- B 渠道 `priority: 1`（优先选中）→ `{"deepseek-chat": "web-deepseek-think"}`
- A 渠道 `priority: 10`（B 失败/被摘除时热路径自动切换）→ `{"deepseek-chat": "deepseek-flash"}`
- **带 `tools` 的请求会自动跳过 B 渠道**：`deepseek-web` 声明 `function_call_supported=false`，网关的能力过滤只把它路由给 `deepseek`（官方 API）。所以 Claude Code / Cline 这类带工具的客户端无需改配置，直接拿到官方通道。

```
客户端（model=deepseek-chat）
   │
   ├─ 带 tools ──► [能力过滤：仅 function_call=true] ──► deepseek 官方 API (priority 10)
   │
   └─ 纯对话 ──► 候选按 priority 分层：web-deepseek(1) ──失败──► deepseek 官方 API(10)
                     │
                     └─ 会话复用：同一话题第 2 轮起只发增量（prompt=最后一条 user + parent_message_id）
```

---

## 1. 前置条件

以下三样都不随 RevGate 分发，需要你自己准备：

1. **`wasmtime`**：用 wasmtime 在本地执行 DeepSeek 前端的 PoW wasm（`sha3_wasm_bg.wasm` 的 `wasm_solve`）。
   ```bash
   uv pip install wasmtime        # 或在 venv 里 pip install wasmtime
   ```
   （`packages/revgate-adapters` 已把它列为可选依赖：`deepseek-web = ["wasmtime>=30"]`。）
2. **`sha3_wasm_bg.wasm`**：从 chat.deepseek.com 前端拿（推荐，跟着站点更新）：
   - 浏览器登录 https://chat.deepseek.com → DevTools → Network → 过滤 `wasm` → 刷新页面 → 找到 `sha3_wasm_bg.*.wasm`（约 26KB）→ 保存到服务器，例如 `/opt/revgate/data/sha3_wasm_bg.wasm`。
   - 已用社区项目内附的同名 wasm 验证：样例挑战（challenge `34d4c3…`、salt `6c3a96…`、difficulty 144000）解得 nonce `86022`，与社区公开答案一致（约 60ms）。
3. **`user_token`**：浏览器登录 chat.deepseek.com → DevTools → Application → Local Storage → `https://chat.deepseek.com` → 键 `userToken` → 它的值是一段 JSON，取其中 `value` 字段（以 `.` 分隔的长串）填到渠道配置 `user_token`。
   - 这是登录态凭据，等同于账号密码，**只填在渠道配置里**；过期/退出登录后重新复制即可（心跳或请求报 HTTP 401 就是信号）。

---

## 2. 渠道配置

管理台「渠道」→ 新增渠道：

| 字段 | 值 |
|---|---|
| 名称 | `deepseek-web`（随意） |
| 适配器类型 | `deepseek-web` |
| 优先级 | `1`（B 为主） |
| 模型 | 留空 = 用默认 5 个预设（见下表），也可以只填你要用的 |
| 模型映射 | `{"deepseek-chat": "web-deepseek-think"}`（见第 4 节的统一模型名方案） |
| 配置 JSON | 见下 |

```json
{
  "user_token": "粘贴 localStorage.userToken 的 value",
  "pow_wasm": "/opt/revgate/data/sha3_wasm_bg.wasm",
  "base_url": "https://chat.deepseek.com",
  "models": ["web-deepseek", "web-deepseek-think", "web-deepseek-search", "web-deepseek-search-think", "web-deepseek-pro"],
  "max_cached_sessions": 8,
  "timeout": 300
}
```

可选字段：`cookie`（如果账号所在网络需要 cookie，把整段 Cookie 字符串填进来）、`client_version`（默认 `2.2.0`，站点升级后如遇 4xx 先来这里核对）、`client_headers`（追加/覆盖 `x-client-*` 头）、`model_presets`（自定义模型名 → 开关组合）、`user_agent`。

建完后点管理台「测试」：它会调一次 `POST /api/v0/chat_session/create` 探活（不消耗对话额度）。返回 `ok` 即可发真实请求。

---

## 3. 模型名与网页开关

网页端没有 OpenAI 式的模型枚举，只有「默认 / 专家」两种 `model_type` 加上「深度思考 `thinking_enabled`」「联网搜索 `search_enabled`」两个开关，所以 `deepseek-web` 用**模型名 = 开关组合**：

| 模型名 | `model_type` | `thinking_enabled` | `search_enabled` | 说明 |
|---|---|---|---|---|
| `web-deepseek` | `default` | false | false | 快速直接答 |
| `web-deepseek-think` | `default` | true | false | 深度思考（R1 式，输出带 `reasoning_content`） |
| `web-deepseek-search` | `default` | false | true | 联网搜索 |
| `web-deepseek-search-think` | `default` | true | true | 深度思考 + 联网搜索 |
| `web-deepseek-pro` | `expert` | true | false | 专家模式（网页端不支持同时联网搜索，代码强制 `search=false`） |

- 请求里额外带 `thinking: true/false`、`search: true/false`（OpenAI `extra_body`）会覆盖预设的开关。
- 不在预设里的模型名会按名字猜：含 `pro`/`expert` → `expert`，含 `think`/`reason` → 开思考，含 `search` → 开搜索。也可以用 `model_presets` 自定义。

---

## 4. 客户端怎么用（统一模型名，B 为主 A 为辅）

**B 渠道（deepseek-web，priority 1）**，模型映射：
```json
{"deepseek-chat": "web-deepseek-think", "deepseek-reasoner": "web-deepseek-pro"}
```
**A 渠道（deepseek 官方 API，priority 10）**，模型映射：
```json
{"deepseek-chat": "deepseek-flash", "deepseek-reasoner": "deepseek-v4-pro"}
```
客户端始终只写 `deepseek-chat` / `deepseek-reasoner`：

- 纯对话 → 先走 B（网页版）；B 报错或连续失败被摘除（`healthy=false`）→ **同一次请求内**就切换到 A。
- 需要思考链的客户端 → 用 `deepseek-reasoner` 走 B 的专家模式；或直接指定 `web-deepseek-think`。
- 带 `tools`/`functions` 的请求 → 能力过滤自动跳过 B，直达 A（官方 API 支持 function calling；网页版不支持，**不模拟**）。
- `/v1/messages`（Claude Code 等）：带 tools 的请求天然走 A；不带 tools 的纯对话会走 B。

> 注意：`deepseek`（官方）渠道配置里的 `thinking` 默认 `{type: enabled}`，思考模式在官方 API 上默认开启；若不想消耗思考 token 可在 A 渠道 config 里写 `"thinking": null`。

---

## 5. 会话复用机制（多轮为什么不断片）

网页对话是「一个 `chat_session_id` + 每轮带 `parent_message_id`（上轮回复 id）」。OpenAI 客户端每轮都发**完整历史**，适配器用 `revgate_adapters.session.ConversationStore` 决策：

1. 以**首条 user 消息**做指纹（同主题落到同一条记录）；
2. 若客户端回放的「上一条 assistant 消息」**等于**我们上轮返回的正文，且最后一条是 user → **复用**：同一个 `chat_session_id`，`prompt` 只发最后一条 user 文本，带 `parent_message_id`；
3. 否则（新话题、改写了历史、首轮）→ **新建** `chat_session_id`，把完整历史拼成 `System:/User:/Assistant:/Tool result:` 标签 prompt 一次发出。

上限 `max_cached_sessions`（默认 8，LRU）：超出后最早的记录被淘汰，对应网页会话被放弃（网页端仍保留历史，但网关不再续用）。续用失败（网页会话过期等）会自动丢弃记录，下一次请求重建。

**限制**：会话记录在进程内存（`GatewayService._adapters` 的适配器实例上），多 worker / 重启后丢失，只影响「增量复用」，不影响正确性（下一轮会退化成新建会话 + 全量历史 prompt）。

---

## 6. 协议与实现要点（排错/二次开发用）

一次请求的 3 个上游调用：

1. `POST /api/v0/chat_session/create` `{}` → `data.biz_data.chat_session.id`
2. `POST /api/v0/chat/create_pow_challenge` `{"target_path":"/api/v0/chat/completion"}` → `data.biz_data.challenge`
   - 适配器本地解 PoW：`wasm_solve(retptr, challenge, prefix=f"{salt}_{expire_at}_", difficulty)`，`retptr` 返回 `i32 status`（非 0 成功）+ `f64 answer`；把 `{algorithm, challenge, salt, answer, signature, target_path}` 做 base64 放进请求头 `x-ds-pow-response`（一次性，每次请求重新领）。
3. `POST /api/v0/chat/completion`，请求体：
   ```json
   {"chat_session_id": "...", "parent_message_id": null, "model_type": "default", "prompt": "...",
    "ref_file_ids": [], "thinking_enabled": true, "search_enabled": false, "action": null, "preempt": false}
   ```
   响应是 SSE：
   - `event: ready` → `response_message_id`（下一轮 `parent_message_id`）
   - `event: update` → JSON-Patch 语义（`p`/`o`/`v`）：
     - `response/fragments` APPEND：新片段，`type=THINK` → `reasoning_content`，`type=RESPONSE` → `content`，`type=SEARCH/SEARCH_REF` → 以 `\n[search] ...\n` 记入思考流；
     - `response/fragments/-1/content` APPEND：当前片段正文增量，按当前片段类型归到 reasoning / content；
     - `accumulated_token_usage` → 作为 `usage.completion_tokens`（网页端不给 prompt tokens，`prompt_tokens=0`）；
   - `event: close` → 结束。

适配器把 `reasoning_content` / `content` 以 `Delta` 流式吐出，网关再按入口协议转成 OpenAI chunk 或 Anthropic `thinking`/`text` 块。

---

## 7. 已知限制与风险

- **不支持 function calling**（能力声明为 false，带 tools 的请求自动走官方 API 通道）。社区有「提示词注入 JSON/XML 工具协议」方案，本版本未实现。
- **未做网页端文件上传**（`ref_file_ids` 恒空），`image_url`/文件内容不会发给网页。
- **网页端风控**：PoW + 可能的 WAF/人机校验。请**低频、个人用途**，不要多账号并发刷；一账号一渠道，失败由网关切到官方 API 即可。若出现 4xx/403 且提示 PoW 无效，检查是否被风控或被限流；换新 `user_token`/降低频率。合规口径与 free-one-api 一致：只走网页正常 UI 的接口流程，不逆向私有加密协议、不绕验证码/风控、不伪造浏览器指纹。
- **接口易变**：路径、请求头版本号（`x-client-version`）、事件字段都可能变；选择器式的兼容点在 `deepseek_web.py` 的常量区与 `process_update()`，管理台「重载适配器」可热更新。
- **`test()` 语义**：用 `chat_session/create` 探活，会在账号下新建空会话（不消耗对话额度）；高频心跳没必要，默认 30 分钟一次即可。
- **未在真实账号上回归验证**：本版本的协议实现依据 2026-09 社区验证过的公开行为规格 + 单测（MockTransport）；PoW 求解器已用真实 wasm 与公开样例挑战验证（`86022`）。真实 `userToken` 的端到端调用需要你在服务器上跑一次确认（**未验证**项）。
- 仅适合个人/自用；对外提供服务时请注意 DeepSeek 服务条款。

---

## 8. 部署（可直接粘贴给服务器上的 AI 助手 / OrcaTerm AI）

> 帮我部署 RevGate 的 DeepSeek 网页版渠道：
> 1. 在 revgate 项目目录执行 `uv pip install wasmtime`；
> 2. 把 `sha3_wasm_bg.wasm` 放到 `/opt/revgate/data/sha3_wasm_bg.wasm`（我会自己在浏览器 DevTools 下载后上传）；
> 3. 在 `config.yaml` 的 `gateway` 下加 `balance_strategy: balanced`，`adapters` 下可按 `config.example.yaml` 的 `deepseek-web` 段补默认值；
> 4. 重启 revgate 服务（systemd：`systemctl restart revgate`）；
> 5. 打开管理台「渠道」新增 `deepseek-web` 渠道：优先级 1，配置 JSON 用 `docs/deepseek-web.md` 第 2 节的模板（`user_token`、`pow_wasm` 填好），模型映射填 `{"deepseek-chat":"web-deepseek-think"}`；再新增 `deepseek` 官方渠道优先级 10、模型映射 `{"deepseek-chat":"deepseek-flash"}` 作为兜底；
> 6. 点「测试」确认两个渠道都通过，然后用 curl 调一次 `/v1/chat/completions`（model=deepseek-chat）确认返回正常，再查管理台日志里实际命中的渠道名。

---

## 9. FAQ

**Q：报 `deepseek-web 需要 wasmtime 才能解 PoW`？**
A：部署环境没装 wasmtime，`uv pip install wasmtime` 后重启服务。

**Q：报 `找不到 PoW wasm 文件`？**
A：渠道配置 `pow_wasm` 路径不对；确认文件存在且服务进程有读权限。

**Q：心跳/请求报 HTTP 401？**
A：`user_token` 过期或复制错了（要取 `userToken` JSON 里的 `value` 字段）。重新登录复制并修改渠道配置（保存即生效，适配器实例会按配置变化自动重建）。

**Q：请求返回 `no_channel` 且提示 function call？**
A：客户端带了 `tools`，而只有 `deepseek-web` 渠道。按第 4 节加一个 `deepseek` 官方渠道即可。

**Q：为什么第二轮对话像是「从头开始」？**
A：会话复用要求客户端原样回放上一轮的 assistant 内容（不能改写/截断）；如果客户端改写了历史或首条 user 变了，就会开新网页会话。单次请求仍然带着完整历史拼成的 prompt，模型不会丢上下文，只是少了网页端的会话延续。

**Q：`reasoning_content` 怎么拿到？**
A：用 `web-deepseek-think` / `web-deepseek-search-think` / `web-deepseek-pro`（或请求体带 `"thinking": true`）。OpenAI 入口放在 `delta.reasoning_content`；Anthropic 入口放在 `thinking` 内容块。搜索片段会以 `\n[search] ...\n` 形式混在 thinking 里（未单独结构化）。