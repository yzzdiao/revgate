# 适配器开发指南

适配器是 RevGate 里唯一需要按上游改动的部分，本文是写「逆向/网页会话型」适配器前的必读清单。

## 1. 接口合同

```python
from revgate_core import Adapter, AdapterError, ChatRequest, Delta, register_adapter

@register_adapter
class MyAdapter(Adapter):
    type_name = "my-site"                 # 唯一类型名，管理台下拉与 channel.type 用它
    description = "一句话说明"            # 管理台展示
    config_template = {"base_url": "...", "token": "...", "models": ["my-model"]}

    def supported_models(self) -> list[str]:        # 可选覆盖
        return list(self.config.get("models") or ["my-model"])

    async def test(self) -> tuple[bool, str]:       # 心跳/手动测试，禁止抛异常
        ...

    async def chat(self, req: ChatRequest):         # 必须是 async generator
        yield Delta(content="...")
        ...
        yield Delta(finish_reason="stop", usage={...})
```

要点：

- `chat` 必须是**异步生成器**（函数体里有 `yield`）；失败直接 `raise AdapterError("原因")`，服务层会捕获、记状态、触发失败切换。
- `Delta` 字段：`content`（正文片段）、`reasoning`（思考过程，会映射为 `reasoning_content`）、`tool_calls`（OpenAI 流式 `delta.tool_calls` 片段原样透传，`index` 标识第几个调用，`function.arguments` 按片段累加）、`finish_reason`、`usage`、`model`。没有内容可 yield 时不要 yield 空 Delta。
- **能力声明**（v0.4，选渠道的硬过滤依据，也可覆写为普通方法按配置动态判断）：
  `function_call_supported()`（默认 True；带 `tools`/`functions` 的请求只会路由到声明 True 的渠道）、
  `stream_mode_supported()`（默认 True）、`multi_round_supported()`（默认 True）、
  `supported_path()`（默认 `/v1/chat/completions`）、`config_comment()`（默认取类 docstring 首段，管理台显示）。
  例：`mock-echo`/`web-session`/`deepseek-web` 声明 `function_call_supported() -> False`。
- **适配器实例的生命周期**：`GatewayService.get_adapter(channel)` 按渠道缓存实例（`type` 或 `config` 变化时自动重建；管理台「重载适配器」会清空缓存）。
  所以**会话型适配器可以把状态挂在 `self` 上**（`deepseek-web` 的 `self.store = ConversationStore(...)` 就靠这个跨请求存活）；普通适配器无状态、共用实例也安全。注意仍是单进程内存态。
- `test()` 返回 `(False, msg)` 而不是抛异常——抛异常也会被 watchdog 兜住，但自己返回更可控、错误信息更干净。
- 配置来源：`config.yaml.adapters[type]`（全局默认）被 `channel.config`（渠道级）覆盖后传入 `__init__(self, config)`。

## 2. 写一个网页会话型逆向适配器的步骤

1. 抓包确定三件事：鉴权头/ Cookie、请求体字段、响应格式（SSE 还是整包 JSON）
2. 复制 `packages/revgate-adapters/src/revgate_adapters/web_session.py` 到你的插件目录（如 `my_adapters/my_site.py`）
3. 改 `config_template` / `_build_payload` / `_extract_delta` / `test()`
4. 在 `config.yaml` 的 `plugins` 里加 `my_adapters.my_site`（模块导入即注册）
5. 管理台新增渠道选 `my-site`，点「测试」通过后发一次真实请求

## 3. 逆向适配器的坑（按经验从高频到低频）

- **心跳别打聊天接口**：用用户信息/会话列表之类的轻量 GET 做 `test()`，否则每次巡检烧额度、还容易触发风控。
- **风控与指纹**：固定 `User-Agent`、必要时带全浏览器头；不要高频并发重试同一个账号。渠道按账号拆（一账号一渠道，同 priority 轮询），被风控时只挂一个渠道。
- **流式分帧不稳定**：上游可能把一段文字拆成多个字段（`delta.content` / `delta.reasoning_content` / 自定义字段），用抓包对照 `_extract_delta` 兜底分支。
- **会话/对话 ID**：多轮场景部分站点要求带 `conversation_id`/`parent_message_id`。不要每轮新建会话（网页端上下文就断了），也不要把完整历史当一条 prompt 硬塞（模型会当引用文本）。用 `revgate_adapters.session.ConversationStore`：
  ```python
  from revgate_adapters.session import ConversationStore

  class MySiteAdapter(Adapter):
      def __init__(self, config):
          super().__init__(config)
          self.store = ConversationStore(int(config.get("max_cached_sessions", 8)))

      async def chat(self, req):
          plan = self.store.plan_turn(req.messages)          # 判定能否续用远端会话 + 得到本轮 prompt
          if plan.reuse:
              remote_id, parent = plan.record.remote_session_id, plan.record.parent_message_id
          else:
              remote_id, parent = await self._create_remote_session(), None
          # ... 用 plan.prompt 发请求，流式 yield Delta；同时拿新回复 id 与 assistant 正文 ...
          self.store.commit(plan, remote_session_id=remote_id, parent_message_id=new_msg_id, assistant_text=full_text)
  ```
  判据（`plan_turn` 内置）：同一条首 user 指纹 + 客户端回放的上一轮 assistant 正文与记录一致 + 末条是 user → 复用（prompt 只发最后一条 user）；否则 `flatten_messages()` 把完整历史拼成带 `System:/User:/Assistant:/Tool result:` 标签的 prompt 新建会话。续用失败时要 `self.store.drop(...)`。完整参考实现见 `deepseek_web.py`。
  状态存 `self` 上为什么可行？因为 v0.4 起适配器实例随渠道缓存长期存活（见第 1 节）。
- **中途失败不可切换**：首个 Delta 吐出去之后没法无感换渠道（这是所有网关的共性）。如果上游容易「开头成功、中途 429」，v0.2 已提供 `gateway.first_token_timeout`（首 token 超时即在「首个 Delta 前」判定失败并切换候选）；更细的「缓冲半句再发」仍在路线图中。
- **改完适配器不用重启**：`@register_adapter` 的类在模块 import 时注册；管理台点「重载适配器」或 `POST /admin/api/adapters/reload` 会对所有已注册模块（含 `config.plugins`）执行 `importlib.reload`，下一个请求即生效。注意 reload 期间模块级临时状态会重置，不要在模块全局变量里存会话/缓存。
- **超时**：`test()` 的 timeout 由 `watchdog.timeout` 兜底；`chat` 里 httpx 超时建议 120~180s，SSE 读使用 `client.stream` 逐行读。
- **错误要带上原文**：`AdapterError(f"HTTP {status}: {body[:300]}")`，日志表 `last_error` 只存前 2000 字，够排查。

## 4. 最小测试写法（不访问外网）

用 `httpx.MockTransport` 注入到 `config["_transport"]`：

```python
import httpx
from revgate_adapters.openai_compat import OpenAICompatAdapter

def handler(request):
    return httpx.Response(200, headers={"content-type": "text/event-stream"},
                          content=b'data: {"choices":[{"delta":{"content":"hi"}}]}\n\ndata: [DONE]\n\n')

adapter = OpenAICompatAdapter({"base_url": "https://up.test/v1", "api_key": "k",
                               "_transport": httpx.MockTransport(handler)})
deltas = [d async for d in adapter.chat(ChatRequest(model="m", messages=[{"role": "user", "content": "x"}]))]
assert "".join(d.content or "" for d in deltas) == "hi"
```

自己的适配器也照此写测试：一条成功流、一条 HTTP 报错、一条 `test()` 探活。

## 5. 内置适配器速查

| type | 用途 | 关键配置 |
|---|---|---|
| `openai-compat` | 任意 OpenAI 兼容上游（正规渠道） | `base_url`, `api_key`, `models`, `timeout` |
| `deepseek` | DeepSeek 官方专用 API（A 通道；继承 openai-compat，默认思考参数，支持 function calling） | `api_key`（必填）, `base_url`, `models`, `thinking`, `reasoning_effort`, `timeout` |
| `deepseek-web` | DeepSeek 网页版逆向（B 通道；wasm PoW + SSE 增量 + 会话复用；**不支持 function calling**） | `user_token`（必填）, `pow_wasm`（必填，本机 wasm 路径）, `base_url`, `models`, `max_cached_sessions`, `timeout`, `cookie` |
| `doubao-web` | 豆包网页版逆向（Cookie + SSE 增量 + 深度思考；**不支持原生 function calling**，带 tools 时网关做提示词模拟） | `cookie`（必填，含 `sessionid`）, `ms_token`（可选）, `base_url`, `models`, `timeout`, `max_prompt_chars`, `test_prompt`（留空则心跳只做格式体检，不污染对话） |
| `web-session` | 网页会话型逆向模板（改造成具体站点；不支持 function calling） | `base_url`, `path`, `token`, `headers`, `models` |
| `mock-echo` | 本地回显，联调/测试 | `models`, `prefix` |
| `my-relay` | `examples/custom_relay.py` 示例插件 | `base_url`, `api_key`, `extra_headers`, `models` |