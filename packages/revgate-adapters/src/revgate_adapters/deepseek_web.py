"""DeepSeek 网页版（chat.deepseek.com）逆向适配器 —— RevGate 的「B 通道」。

协议要点（2026-09 由社区逆向验证；RevGate 按行为规格 clean-room 重写，未拷贝任何上游代码）：

1. 鉴权：``Authorization: Bearer <userToken>``，userToken 来自浏览器 localStorage（JSON 的 value 字段）。
   另需 ``x-client-platform: web / x-client-version / x-client-locale / x-client-bundle-id`` 几个头。
2. 建会话：``POST /api/v0/chat_session/create`` ``{}`` → ``data.biz_data.chat_session.id``。
3. 领 PoW 挑战：``POST /api/v0/chat/create_pow_challenge`` ``{"target_path": "/api/v0/chat/completion"}``
   → ``data.biz_data.challenge = {algorithm, challenge, salt, signature, difficulty, expire_at}``。
4. 解 PoW：算法 ``DeepSeekHashV1`` 是 DeepSeek 前端自带的 wasm（sha3_wasm_bg.wasm）里的 ``wasm_solve``。
   本适配器用 wasmtime 加载**你自己下载的**该 wasm 在本地求解（不随包分发 DeepSeek 的二进制），
   解出的 answer 与 challenge 其余字段拼成 JSON 再 base64，放到请求头 ``x-ds-pow-response``。
5. 对话：``POST /api/v0/chat/completion``，体：
   ``{chat_session_id, parent_message_id, model_type: "default"|"expert", prompt, ref_file_ids: [],
      thinking_enabled, search_enabled, action: null, preempt: false}``
   上行是 SSE：``event: ready`` 带 ``response_message_id``（下一轮作 parent_message_id）；
   ``event: update``（2026-12 实测事件名为 ``update_session``）是 JSON-Patch 增量（``p``/``o``/``v``）：
   ``response/fragments`` 列表（``o=APPEND`` 或 o 缺省的整表快照）里 type=THINK 的片段进 reasoning、
   type=RESPONSE 进 content，后续 ``p == "response/fragments/-1/content" && o == "APPEND"`` 或无 p/o 的
   裸字符串增量归到当前片段通道；按片段 id 记录已吐字符数做 diff，避免整表快照重复输出；
   ``accumulated_token_usage`` 给出本轮累计 token；``event: close`` 结束。
6. 多轮会话：远端网页会话由 :class:`~revgate_adapters.session.ConversationStore` 复用，
   命中判据见 session.py（首条 user 一致 + 客户端回放的上轮 assistant 与本地记录一致）。

限制（如实标注）：
- 原生不支持 OpenAI function calling：由网关 `revgate_core.toolcall` 做提示词模拟（v0.8.1），
  带 tools 的请求也能走本渠道；模拟失败时才会回落官方 API 渠道。
- 需要用户自备登录态 userToken 与 sha3_wasm_bg.wasm，且需要 ``pip install wasmtime``。
- 会话记录只存在进程内存，多 worker 部署时各进程独立。
"""
from __future__ import annotations

import asyncio
import base64
import datetime as _dt
import json
import logging
import os
import re
import threading
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any

import httpx

from revgate_core.adapter import Adapter, AdapterError, ChatRequest, Delta, register_adapter

from .session import ConversationStore, TurnPlan

log = logging.getLogger("revgate.adapters.deepseek_web")

DEFAULT_BASE_URL = "https://chat.deepseek.com"
COMPLETION_PATH = "/api/v0/chat/completion"
CHALLENGE_PATH = "/api/v0/chat/create_pow_challenge"
SESSION_CREATE_PATH = "/api/v0/chat_session/create"

# 网页端输入长度上限：正常先按 30000 字符发，超长时压到 8000 字符重试一次
DEFAULT_MAX_PROMPT_CHARS = 30000
LENGTH_RETRY_CHARS = 8000

# 账号在网页端被登出/风控时，上游回这些信息；要翻译成「去重新扫码」的可操作提示
_AUTH_HINTS = (
    "invalid_token",
    "authorization failed",
    "authorization required",
    "please log in again",
    "usertoken 无效",
    "token 失效",
    "unauthorized",
)
TOKEN_EXPIRED_HINT = (
    "deepseek-web 渠道账号已在 DeepSeek 侧登出（userToken 失效）："
    "请到控制台「我的 DeepSeek」重新扫码登录后再试"
)

_LENGTH_HINTS = ("input_exceeds_limit", "内容超长", "content too long", "context length", "too many tokens")


def is_length_error(message: str) -> bool:
    """上游是否报「输入太长」，这类错误应该压缩上下文重试，而不是判定渠道故障。"""
    low = (message or "").lower()
    return any(h.lower() in low for h in _LENGTH_HINTS)


# 按角色分段切开 prompt（System 内容里本身可能带空行，不能直接按 \n\n 切）
_ROLE_SPLIT = re.compile(
    r"\n\n(?=(?:System|Developer|User|Assistant|Assistant \(tool_call\)|Tool result):\n)"
)
_SHRINK_NOTE = "（上下文过长，已省略较早的中间内容）"


def _clip_head(text: str, cap: int) -> str:
    """系统提示超长时留头（身份/角色）留尾（工具与输出协议），中间省略。"""
    if cap <= 0 or len(text) <= cap:
        return text
    mark = "\n\n（系统提示过长，中间已省略）\n\n"
    if cap <= len(mark) + 40:
        return text[: max(0, cap)]
    keep_head = (cap - len(mark)) // 2
    keep_tail = cap - len(mark) - keep_head
    return text[:keep_head] + mark + text[-keep_tail:]


def is_auth_error(message: str) -> bool:
    """是否是「账号掉登录 / token 失效」这类需要重新扫码的错误。"""
    low = (message or "").lower()
    return any(h.lower() in low for h in _AUTH_HINTS)


def shrink_prompt(prompt: str, limit: int) -> str:
    """把超过 limit 的 prompt 压到上限内。

    保留策略：当前这一问（最后一段）必须完整保留；System 段留头留尾（工具/输出协议通常在尾部）；
    其余较早的历史从最近往前尽量保留。
    """
    if limit <= 0 or len(prompt) <= limit:
        return prompt
    segs = _ROLE_SPLIT.split(prompt)
    head = ""
    rest = segs
    if segs and segs[0].startswith(("System:", "Developer:")):
        head = segs[0]
        rest = segs[1:]

    # 1) 最后一段（当前提问）先占位，最多吃掉 1/3 上限
    tail: list[str] = []
    if rest:
        last = rest[-1]
        cap = max(200, limit // 3)
        tail = [last if len(last) <= cap else last[:cap] + "…"]
        rest = rest[:-1]

    overhead = len(_SHRINK_NOTE) + 4 + sum(len(x) + 2 for x in tail)
    budget = limit - overhead

    # 2) System：有历史时最多占 60% 余量，避免把当前提问挤掉
    if head:
        head_cap = int(budget * 0.6) if rest else budget
        head = _clip_head(head, head_cap)
        budget -= len(head) + 2

    # 3) 中间历史从最近往前塞
    kept: list[str] = []
    for block in reversed(rest):
        if len(block) + 2 > budget:
            break
        kept.append(block)
        budget -= len(block) + 2
    kept.reverse()

    parts = [p for p in [head, _SHRINK_NOTE if kept else "", *kept, *tail] if p]
    return "\n\n".join(parts)


# 注意：这是浏览器 localStorage 里 userToken 的接口；部分版本路径可能变化，故允许 config 覆盖
USER_INFO_PATH = "/api/v0/users/current"

DEFAULT_CLIENT_HEADERS = {
    "x-client-platform": "web",
    "x-client-version": "2.2.0",
    "x-client-locale": "zh_CN",
    "x-client-bundle-id": "com.deepseek.chat",
}
DEFAULT_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/136.0.0.0 Safari/537.36"
)

# 对外模型名 → 网页端开关组合（deepseek-web 渠道默认暴露这 5 个模型名；可用 config.model_presets 覆盖）
DEFAULT_MODEL_PRESETS: dict[str, dict[str, Any]] = {
    "web-deepseek": {"model_type": "default", "thinking": False, "search": False},
    "web-deepseek-think": {"model_type": "default", "thinking": True, "search": False},
    "web-deepseek-search": {"model_type": "default", "thinking": False, "search": True},
    "web-deepseek-search-think": {"model_type": "default", "thinking": True, "search": True},
    "web-deepseek-pro": {"model_type": "expert", "thinking": True, "search": False},
}


# ---------------------------------------------------------------------------
# PoW 求解（wasmtime 加载 DeepSeek 前端 wasm）
# ---------------------------------------------------------------------------
class DeepSeekPowSolver:
    """用 wasmtime 跑 sha3_wasm_bg.wasm 的 ``wasm_solve``。

    调用约定（wasm-bindgen 导出）：
        retptr = __wbindgen_add_to_stack_pointer(-16)   # 16 字节返回槽：i32 status @+0, f64 answer @+8
        ptr = __wbindgen_export_0(len, 1)               # malloc(size, align)
        wasm_solve(retptr, challenge_ptr, challenge_len, prefix_ptr, prefix_len, difficulty:f64)
    prefix = f"{salt}_{expire_at}_"；status!=0 表示找到解，answer 取整即 nonce。
    """

    def __init__(self, wasm_path: str):
        self.wasm_path = wasm_path
        self._lock = threading.Lock()
        self._store = None
        self._memory = None
        self._solve = None
        self._malloc = None
        self._stack = None

    def _ensure_loaded(self) -> None:
        if self._store is not None:
            return
        try:
            import wasmtime  # 延迟导入：只有 deepseek-web 渠道才需要
        except ImportError as e:  # pragma: no cover - 取决于部署环境
            raise AdapterError(
                "deepseek-web 需要 wasmtime 才能解 PoW：请在部署环境执行 "
                "`pip install wasmtime`（或 `uv pip install wasmtime`）后重试"
            ) from e
        import os

        if not self.wasm_path or not os.path.exists(self.wasm_path):
            raise AdapterError(
                f"deepseek-web 找不到 PoW wasm 文件: {self.wasm_path!r}。"
                "请在渠道配置 pow_wasm 里填写 sha3_wasm_bg.wasm 的绝对路径（获取方式见 docs/deepseek-web.md）"
            )
        store = wasmtime.Store()
        module = wasmtime.Module.from_file(store.engine, self.wasm_path)
        instance = wasmtime.Instance(store, module, [])
        exports = instance.exports(store)
        self._store = store
        self._memory = exports["memory"]
        self._solve = exports["wasm_solve"]
        self._malloc = exports["__wbindgen_export_0"]
        self._stack = exports["__wbindgen_add_to_stack_pointer"]

    def _write_str(self, text: str) -> tuple[int, int]:
        import wasmtime  # noqa: F401

        data = text.encode("utf-8")
        ptr = self._malloc(self._store, len(data), 1)
        self._memory.write(self._store, data, ptr)
        return ptr, len(data)

    def solve(self, challenge: dict[str, Any]) -> int:
        """解 DeepSeekHashV1 挑战，返回 nonce（int）。"""
        import struct

        with self._lock:
            self._ensure_loaded()
            prefix = f"{challenge['salt']}_{challenge['expire_at']}_"
            ret = self._stack(self._store, -16)
            try:
                cp, cl = self._write_str(str(challenge["challenge"]))
                pp, pl = self._write_str(prefix)
                self._solve(self._store, ret, cp, cl, pp, pl, float(challenge["difficulty"]))
                raw = bytes(self._memory.read(self._store, ret, ret + 16))
            finally:
                self._stack(self._store, 16)
            status = struct.unpack("<i", raw[:4])[0]
            answer = struct.unpack("<d", raw[8:16])[0]
        if status == 0:
            raise AdapterError("DeepSeekHashV1: wasm 在 difficulty 范围内没有找到解")
        return int(answer)

    def make_header(self, challenge: dict[str, Any], answer: int, target_path: str) -> str:
        payload = {
            "algorithm": challenge.get("algorithm") or "DeepSeekHashV1",
            "challenge": challenge["challenge"],
            "salt": challenge["salt"],
            "answer": answer,
            "signature": challenge["signature"],
            "target_path": target_path,
        }
        return base64.b64encode(json.dumps(payload, separators=(",", ":")).encode("utf-8")).decode("ascii")


# ---------------------------------------------------------------------------
# SSE 增量状态机
# ---------------------------------------------------------------------------
@dataclass
class _StreamState:
    response_message_id: Any = None
    current: str = "reasoning"  # "reasoning" | "output"
    content_parts: list[str] = field(default_factory=list)
    reasoning_parts: list[str] = field(default_factory=list)
    tokens: int = 0
    # 每个片段（按 id；无 id 时按 (列表内位置, 类型)）已经吐出的字符数：
    # 上游在片段结束时会把「完整 fragments 列表」再推一遍（p=response/fragments，o 缺省），
    # 靠这个只吐增量、不重复吐已经流过的 text
    frag_emitted: dict[Any, int] = field(default_factory=dict)
    last_frag_key: Any = None
    status: str | None = None

    def emit(self, channel: str, text: str, key: Any = None) -> Delta | None:
        if not text:
            return None
        if key is not None:
            self.frag_emitted[key] = self.frag_emitted.get(key, 0) + len(text)
        if channel == "reasoning":
            self.reasoning_parts.append(text)
            return Delta(reasoning=text)
        self.content_parts.append(text)
        return Delta(content=text)


def _frag_key(frag: dict[str, Any], index: int) -> Any:
    fid = frag.get("id")
    if fid is not None:
        return ("id", fid)
    return ("noid", index, str(frag.get("type") or ""))


def _consume_fragment(frag: dict[str, Any], key: Any, st: _StreamState) -> Delta | None:
    ftype = str(frag.get("type") or "")
    content = frag.get("content")
    content = content if isinstance(content, str) else ""
    emitted = st.frag_emitted.get(key, 0)
    new_text = content[emitted:] if len(content) > emitted else ""

    if ftype == "THINK":
        st.current = "reasoning"
        st.last_frag_key = key
        return st.emit("reasoning", new_text, key)
    if ftype == "RESPONSE":
        st.current = "output"
        st.last_frag_key = key
        return st.emit("output", new_text, key)
    if ftype in ("SEARCH", "SEARCH_REF"):
        st.current = "reasoning"
        st.last_frag_key = key
        if emitted == 0:
            # 首个快照：一次性把片段包成 [search] 记入思考流
            note = f"\n[search] {content}\n" if content else "\n[search]\n"
            return st.emit("reasoning", note, key)
        return st.emit("reasoning", new_text, key)
    return None


def _consume_fragments(frags: list[Any], st: _StreamState) -> list[Delta]:
    out: list[Delta] = []
    for idx, frag in enumerate(frags):
        if not isinstance(frag, dict):
            continue
        d = _consume_fragment(frag, _frag_key(frag, idx), st)
        if d is not None:
            out.append(d)
    return out


def muted_error_text(body: dict) -> str | None:
    """把 DeepSeek 的 ``biz_code=5 user is muted`` 翻成人话，并带上解禁时间。"""
    if not isinstance(body, dict):
        return None
    data = body.get("data") if isinstance(body.get("data"), dict) else {}
    biz_msg = str(data.get("biz_msg") or "")
    if "muted" not in biz_msg.lower():
        return None
    raw_until = (data.get("biz_data") or {}).get("mute_until")
    cst = _dt.timezone(_dt.timedelta(hours=8))
    try:
        until = _dt.datetime.fromtimestamp(float(raw_until), cst)
    except (TypeError, ValueError):
        return "deepseek-web: DeepSeek 账号被平台禁言（user is muted），暂时无法发消息，请换号或等解禁后重试"
    now = _dt.datetime.now(cst)
    left = until - now
    if left.total_seconds() <= 0:
        return "deepseek-web: DeepSeek 账号刚被禁言过，已到解禁时间，请重试一次"
    hours = int(left.total_seconds() // 3600)
    return (
        f"deepseek-web: DeepSeek 账号被平台禁言（user is muted），"
        f"将于 {until:%Y-%m-%d %H:%M}（北京时间）解禁，还剩约 {hours} 小时。"
        "期间该渠道不可用，请改用其他渠道或换号"
    )


def extract_sse_error(data: dict[str, Any]) -> str | None:
    """从一条 SSE data JSON 里识别上游错误（HTTP 200 但业务失败的几种已知形态）。

    - ``{"type": "error", "content": "...", "finish_reason": "..."}``
    - ``{"v": {"type": "error", "content": "...", "finish_reason": "..."}}``（toast 错误）
    - ``{"code": 40003, "msg": "INVALID_TOKEN"}``（非 SSE 的 JSON 错误包）
    """
    if data.get("type") == "error":
        msg = data.get("content") or data.get("message") or "error"
        fr = data.get("finish_reason")
        return f"deepseek-web 上游错误: {msg}" + (f" ({fr})" if fr else "")
    code = data.get("code")
    if isinstance(code, int) and code >= 40000:
        return f"deepseek-web 上游错误: code={code} msg={data.get('msg') or data.get('message') or ''}"
    v = data.get("v")
    if isinstance(v, dict) and v.get("type") == "error":
        msg = v.get("content") or v.get("message") or "error"
        fr = v.get("finish_reason")
        return f"deepseek-web 上游错误: {msg}" + (f" ({fr})" if fr else "")
    return None


def process_update(data: dict[str, Any], st: _StreamState) -> list[Delta]:
    """把一条 upstream ``update_session`` / ``update`` 事件转成 0..n 个 Delta（同时更新状态机）。

    实测（2026-12-30，chat.deepseek.com）的事件形态：
    - ``{"v": {"response": {...snapshot...}}}``                     整包快照（fragments 全量 + usage）
    - ``{"p": "response/fragments/-1/content", "o": "APPEND", "v": "回答"}`` 当前片段增量
    - ``{"v": "数字"}``（无 p/o）                                     同上，继续追加到当前片段
    - ``{"p": "response/fragments", "v": [{...THINK 全文}, {...RESPONSE 全文}]}`` 片段列表快照（o 缺省 = SET）
    - ``{"p": "response", "o": "BATCH", "v": [{"p": "accumulated_token_usage", "v": 69}, ...]}``
    - ``{"p": "response/status", "o": "SET", "v": "FINISHED"}`` / ``{"updated_at": ...}``
    片段列表/快照都按「每个片段已吐字符数」做增量 diff，避免重复输出。
    """
    out: list[Delta] = []
    v = data.get("v")
    p = data.get("p")
    o = data.get("o")

    # 形态 1：v.response 的整包快照
    if isinstance(v, dict) and isinstance(v.get("response"), dict):
        resp = v["response"]
        if resp.get("message_id") is not None and st.response_message_id is None:
            st.response_message_id = resp.get("message_id")
        if resp.get("status"):
            st.status = str(resp.get("status"))
        out.extend(_consume_fragments(resp.get("fragments") or [], st))
        usage = resp.get("accumulated_token_usage")
        if isinstance(usage, (int, float)):
            st.tokens = int(usage)
        return out

    # 形态 2：fragments 数组（APPEND 新片段，或 o 缺省的整表快照）——按片段 id 增量 diff
    if p == "response/fragments" and isinstance(v, list):
        out.extend(_consume_fragments(v, st))
        return out

    # 形态 3：当前片段正文追加
    if isinstance(v, str):
        if p == "response/fragments/-1/content" and o in ("APPEND", "SET", None):
            d = st.emit(st.current, v, st.last_frag_key if st.last_frag_key is not None else ("cur",))
            if d is not None:
                out.append(d)
            return out
        if p is None and o in ("APPEND", None):
            d = st.emit(st.current, v, st.last_frag_key if st.last_frag_key is not None else ("cur",))
            if d is not None:
                out.append(d)
            return out
        if p == "response/status" and o in ("SET", None):
            st.status = v
        return out

    # 形态 4：token 用量 / 批量补丁 / 状态
    if p == "accumulated_token_usage" and isinstance(v, (int, float)):
        st.tokens = int(v)
    elif p == "response" and o == "BATCH" and isinstance(v, list):
        for patch in v:
            if not isinstance(patch, dict):
                continue
            if patch.get("p") == "accumulated_token_usage" and isinstance(patch.get("v"), (int, float)):
                st.tokens = int(patch["v"])
            elif patch.get("p") == "quasi_status" and isinstance(patch.get("v"), str):
                st.status = patch["v"]
    elif p == "response/status" and isinstance(v, str):
        st.status = v
    return out


# ---------------------------------------------------------------------------
# 适配器
# ---------------------------------------------------------------------------
@register_adapter
class DeepSeekWebAdapter(Adapter):
    """DeepSeek 网页版逆向适配器：userToken + PoW + SSE 增量 + 多轮会话复用。

    需要配置：``user_token``（浏览器 localStorage.userToken 的 value）、``pow_wasm``（sha3_wasm_bg.wasm 路径）；
    可选：``base_url``、``models``、``model_presets``、``max_cached_sessions``、``timeout``、``cookie``。
    不支持 function calling —— 带 tools 的请求会被网关自动路由到支持 function call 的官方 API 渠道。
    """

    type_name = "deepseek-web"
    description = "DeepSeek 网页版（chat.deepseek.com）逆向：userToken + PoW + SSE JSON-Patch 增量，多轮会话复用"
    config_template = {
        "user_token": "浏览器 localStorage.userToken 里的 value（不是整段 JSON）",
        "pow_wasm": "/app/data/sha3_wasm_bg.wasm（Docker 部署填这个容器内路径；裸机部署换成宿主机上 sha3_wasm_bg.wasm 的绝对路径，获取方式见 docs/deepseek-web.md）",
        "base_url": DEFAULT_BASE_URL,
        "models": list(DEFAULT_MODEL_PRESETS),
        "max_cached_sessions": 8,
        "timeout": 300,
        "cookie": "",
    }

    @classmethod
    def emulated_function_call(cls) -> bool:
        # 网页版没有 tools 协议，但可以用提示词模拟（网关 toolcall 层负责编译与解析）
        return True

    @classmethod
    def function_call_supported(cls) -> bool:
        return False

    @classmethod
    def multi_round_supported(cls) -> bool:
        return True

    def __init__(self, config: dict[str, Any]):
        super().__init__(config)
        self.store = ConversationStore(int(config.get("max_cached_sessions", 8) or 8))
        self._pow: DeepSeekPowSolver | None = None

    # ---- 配置辅助 ----
    def _base_url(self) -> str:
        return str(self.config.get("base_url") or DEFAULT_BASE_URL).rstrip("/")

    def _presets(self) -> dict[str, dict[str, Any]]:
        presets = {k: dict(v) for k, v in DEFAULT_MODEL_PRESETS.items()}
        custom = self.config.get("model_presets")
        if isinstance(custom, dict):
            for k, v in custom.items():
                if isinstance(v, dict):
                    presets[str(k)] = dict(v)
        return presets

    def supported_models(self) -> list[str]:
        models = self.config.get("models")
        if isinstance(models, list) and models:
            return [str(m) for m in models]
        return list(self._presets().keys())

    def _resolve_switches(self, model: str, extra: dict[str, Any]) -> dict[str, Any]:
        presets = self._presets()
        if model in presets:
            sw = dict(presets[model])
        else:
            low = model.lower()
            sw = {
                "model_type": "expert" if ("pro" in low or "expert" in low) else "default",
                "thinking": any(k in low for k in ("think", "reason", "pro", "expert")),
                "search": "search" in low,
            }
        # 请求里显式传的开关优先（thinking/search/web_search）
        for req_key, sw_key in (("thinking", "thinking"), ("search", "search"), ("web_search", "search")):
            if isinstance(extra.get(req_key), bool):
                sw[sw_key] = extra[req_key]
        if sw.get("model_type") == "expert":
            sw["search"] = False  # 网页端 expert 模式不开放联网搜索
        return sw

    def _headers(
        self,
        *,
        stream: bool = False,
        pow_header: str | None = None,
        session_id: str | None = None,
    ) -> dict[str, str]:
        token = str(self.config.get("user_token") or self.config.get("token") or "").strip()
        base = self._base_url()
        headers: dict[str, str] = {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "Accept": "text/event-stream, application/json" if stream else "application/json",
            "User-Agent": str(self.config.get("user_agent") or DEFAULT_UA),
            "Origin": base,
            "Referer": f"{base}/a/chat/s/{session_id}" if session_id else f"{base}/",
        }
        client_headers = dict(DEFAULT_CLIENT_HEADERS)
        if isinstance(self.config.get("client_headers"), dict):
            client_headers.update({str(k): str(v) for k, v in self.config["client_headers"].items()})
        if self.config.get("client_version"):
            client_headers["x-client-version"] = str(self.config["client_version"])
        headers.update(client_headers)
        if self.config.get("cookie"):
            headers["Cookie"] = str(self.config["cookie"])
        if pow_header:
            headers["x-ds-pow-response"] = pow_header
        return headers

    def _client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            timeout=float(self.config.get("timeout", 300)),
            transport=self.config.get("_transport"),  # 仅测试注入 httpx.MockTransport
        )

    def _pow_solver(self) -> DeepSeekPowSolver:
        if self._pow is None:
            self._pow = DeepSeekPowSolver(str(self.config.get("pow_wasm") or ""))
        return self._pow

    # ---- 上游接口 ----
    @staticmethod
    def _unwrap(resp: httpx.Response, what: str) -> dict[str, Any]:
        try:
            body = resp.json()
        except ValueError as e:
            raise AdapterError(f"deepseek-web {what}: 非 JSON 响应 HTTP {resp.status_code}: {resp.text[:200]}") from e
        if resp.status_code >= 400:
            msg = body.get("msg") or body.get("message") or str(body)[:200]
            raise AdapterError(f"deepseek-web {what}: HTTP {resp.status_code} {msg}")
        if isinstance(body, dict) and body.get("code") not in (0, None):
            raise AdapterError(f"deepseek-web {what}: code={body.get('code')} msg={body.get('msg')}")
        return body

    async def _create_session(self, client: httpx.AsyncClient) -> str:
        r = await client.post(f"{self._base_url()}{SESSION_CREATE_PATH}", json={}, headers=self._headers())
        body = self._unwrap(r, "create_session")
        try:
            sid = body["data"]["biz_data"]["chat_session"]["id"]
        except (KeyError, TypeError) as e:
            raise AdapterError(f"deepseek-web create_session: 响应缺 chat_session.id: {str(body)[:200]}") from e
        return str(sid)

    async def _pow_header(self, client: httpx.AsyncClient, target_path: str) -> str:
        r = await client.post(
            f"{self._base_url()}{CHALLENGE_PATH}",
            json={"target_path": target_path},
            headers=self._headers(),
        )
        body = self._unwrap(r, "create_pow_challenge")
        try:
            challenge = body["data"]["biz_data"]["challenge"]
        except (KeyError, TypeError) as e:
            raise AdapterError(f"deepseek-web create_pow_challenge: 响应缺 challenge: {str(body)[:200]}") from e

        injected = self.config.get("_pow_solver")  # 测试注入：callable(challenge)->int
        if callable(injected):
            answer = int(injected(challenge))
            return self._pow_solver().make_header(challenge, answer, target_path)
        # wasm 求解是同步 CPU 计算（约几十~几百毫秒），放到线程里避免阻塞事件循环
        answer = await asyncio.to_thread(self._pow_solver().solve, challenge)
        return self._pow_solver().make_header(challenge, answer, target_path)

    # ---- 心跳 ----
    async def test(self) -> tuple[bool, str]:
        # 用 create_pow_challenge 做连通/鉴权体检：不创建 chat_session，避免每次心跳/点测试都在网页端多出一个空对话
        try:
            async with self._client() as client:
                r = await client.post(
                    f"{self._base_url()}{CHALLENGE_PATH}",
                    json={"target_path": COMPLETION_PATH},
                    headers=self._headers(),
                )
            if r.status_code == 401:
                return False, "HTTP 401: userToken 无效或已过期，请重新登录 chat.deepseek.com 复制 localStorage.userToken"
            try:
                body = r.json()
            except ValueError:
                body = {}
            if r.status_code < 400 and (not isinstance(body, dict) or body.get("code") in (0, None)):
                return True, "ok"
            msg = body.get("msg") if isinstance(body, dict) else ""
            return False, f"HTTP {r.status_code}: {msg or r.text[:200]}"
        except Exception as e:  # noqa: BLE001
            return False, f"{e.__class__.__name__}: {e}"

    # ---- 对话 ----
    async def chat(self, req: ChatRequest) -> AsyncIterator[Delta]:
        if not (self.config.get("user_token") or self.config.get("token")):
            raise AdapterError("deepseek-web 未配置 user_token")
        extra = req.extra or {}
        conv_id = (
            extra.get("conversation_id")
            or extra.get("chat_id")
            or extra.get("session_id")
            or extra.get("conversation")
        )
        plan: TurnPlan = self.store.plan_turn(
            req.messages,
            conversation_id=str(conv_id) if conv_id else None,
            sticky_single_turn=bool(self.config.get("sticky_single_turn", True)),
            prefer_continue=bool(extra.get("_tool_continuation")),
        )
        switches = self._resolve_switches(req.model, req.extra or {})

        if os.environ.get("REVGATE_DEBUG_CAPTURE"):
            try:
                from pathlib import Path

                d = Path("/app/data/debug_req")
                d.mkdir(parents=True, exist_ok=True)
                ts = time.strftime("%Y%m%d_%H%M%S") + f"_{int(time.time() * 1000) % 1000:03d}"
                meta = {
                    "ts": ts,
                    "model": req.model,
                    "switches": switches,
                    "reuse": plan.reuse,
                    "is_new": plan.is_new_remote_session,
                    "turns": getattr(plan.record, "turns", None),
                    "rmsgs": len(req.messages or []),
                    "prompt_len": len(plan.prompt or ""),
                }
                (d / f"{ts}_plan.json").write_text(json.dumps(meta, ensure_ascii=False, default=str), encoding="utf-8")
                (d / f"{ts}_prompt.txt").write_text(plan.prompt or "", encoding="utf-8")
            except Exception:  # noqa: BLE001
                pass

        # 网页端有输入长度上限：先按 max_prompt_chars 压缩一次，仍超长再降级到 8k 字符重试一次
        limit = int(self.config.get("max_prompt_chars") or DEFAULT_MAX_PROMPT_CHARS)
        prompts = [shrink_prompt(plan.prompt, limit)]
        if len(prompts[0]) >= LENGTH_RETRY_CHARS:
            smaller = shrink_prompt(plan.prompt, min(LENGTH_RETRY_CHARS, limit))
            if len(smaller) < len(prompts[0]):
                prompts.append(smaller)

        async with self._client() as client:
            try:
                if plan.reuse and plan.record.remote_session_id:
                    session_id = plan.record.remote_session_id
                    parent_message_id = plan.record.parent_message_id
                else:
                    session_id = await self._create_session(client)
                    parent_message_id = None

                st = _StreamState()
                emitted = False
                for idx, prompt in enumerate(prompts):
                    st = _StreamState()
                    try:
                        async for d in self._completion_stream(client, session_id, parent_message_id, prompt, switches, st):
                            emitted = True
                            yield d
                        break
                    except AdapterError as e:
                        if emitted or idx == len(prompts) - 1 or not is_length_error(str(e)):
                            raise
                        log.warning(
                            "deepseek-web 上游报内容超长（本次 %s 字符），压缩到 %s 字符后重试",
                            len(prompt), len(prompts[idx + 1]),
                        )
            except Exception as e:
                # 续用的远端会话可能已被网页端清理/过期：丢掉记录，下次请求自动新建
                if plan.reuse:
                    self.store.drop(plan.record.fingerprint)
                if isinstance(e, AdapterError) and is_auth_error(str(e)) and TOKEN_EXPIRED_HINT not in str(e):
                    raise AdapterError(f"{TOKEN_EXPIRED_HINT}；上游原始信息：{e}") from e
                raise

        assistant_text = "".join(st.content_parts)
        self.store.commit(
            plan,
            remote_session_id=session_id,
            parent_message_id=st.response_message_id if st.response_message_id is not None else parent_message_id,
            assistant_text=assistant_text,
        )
        usage = None
        if st.tokens > 0:
            usage = {"prompt_tokens": 0, "completion_tokens": st.tokens, "total_tokens": st.tokens}
        yield Delta(finish_reason="stop", usage=usage)

    async def _completion_stream(
        self,
        client: httpx.AsyncClient,
        session_id: str,
        parent_message_id: Any,
        prompt: str,
        switches: dict[str, Any],
        st: _StreamState,
    ) -> AsyncIterator[Delta]:
        """发一轮 completion 并解析 SSE（不含会话语义，便于超长时换更短的 prompt 重试）。"""
        pow_header = await self._pow_header(client, COMPLETION_PATH)
        payload = {
            "chat_session_id": session_id,
            "parent_message_id": parent_message_id,
            "model_type": switches.get("model_type", "default"),
            "prompt": prompt,
            "ref_file_ids": [],
            "thinking_enabled": bool(switches.get("thinking")),
            "search_enabled": bool(switches.get("search")),
            "action": None,
            "preempt": False,
        }
        headers = self._headers(stream=True, pow_header=pow_header, session_id=session_id)
        async with client.stream(
            "POST", f"{self._base_url()}{COMPLETION_PATH}", json=payload, headers=headers
        ) as resp:
            if resp.status_code >= 400:
                raw = (await resp.aread()).decode("utf-8", "replace")
                if resp.status_code == 401:
                    raise AdapterError("deepseek-web: HTTP 401 userToken 无效或已过期")
                raise AdapterError(f"deepseek-web completion: HTTP {resp.status_code} {raw[:300]}")

            # 应用层错误有时以 HTTP 200 + application/json 返回（如 {"code":40003,"msg":"INVALID_TOKEN"}）
            ctype = (resp.headers.get("content-type") or "").lower()
            if "text/event-stream" not in ctype:
                raw = (await resp.aread()).decode("utf-8", "replace")
                try:
                    body = json.loads(raw)
                except ValueError:
                    body = None
                if isinstance(body, dict):
                    muted = muted_error_text(body)
                    if muted:
                        raise AdapterError(muted)
                    err = extract_sse_error(body)
                    if err:
                        raise AdapterError(f"{err}（本次 prompt {len(prompt)} 字符）" if is_length_error(err) else err)
                raise AdapterError(f"deepseek-web completion: 非 SSE 响应（content-type={ctype or '?'}）: {raw[:200]}")

            event_name: str | None = None
            data_lines: list[str] = []
            async for line in resp.aiter_lines():
                if line == "":
                    # 一个 SSE 事件结束
                    if data_lines:
                        raw = "\n".join(data_lines)
                        data_lines = []
                        ev, ev_name = raw, event_name
                        event_name = None
                        for d in self._handle_event(ev, ev_name, st, len(prompt)):
                            yield d
                    event_name = None
                    continue
                if line.startswith("event:"):
                    event_name = line[6:].strip()
                elif line.startswith("data:"):
                    data_lines.append(line[5:].lstrip())
            if data_lines:  # 流结束时最后一块没带空行
                for d in self._handle_event("\n".join(data_lines), event_name, st, len(prompt)):
                    yield d
            # 空流保护：上游可能是"假成功"（token 失效/被风控/版本过低 toast），不能当正常回复返回空内容
            if not st.content_parts and not st.reasoning_parts:
                raise AdapterError(
                    "deepseek-web 上游返回空响应（无任何正文/思考增量）：user_token 可能已失效或被风控；"
                    "请重新登录 chat.deepseek.com 更新渠道 user_token 后再试"
                )

    @staticmethod
    def _handle_event(raw: str, event_name: str | None, st: _StreamState, prompt_chars: int = 0) -> list[Delta]:
        text = raw.strip()
        if not text or text == "[DONE]":
            return []
        try:
            data = json.loads(text)
        except ValueError:
            return []
        if not isinstance(data, dict):
            return []
        err = extract_sse_error(data)
        if err:
            if is_length_error(err):
                raise AdapterError(f"{err}（本次 prompt {prompt_chars} 字符）")
            raise AdapterError(err)
        if event_name == "ready":
            if data.get("response_message_id") is not None:
                st.response_message_id = data["response_message_id"]
            return []
        if event_name in ("title", "close"):
            return []
        return process_update(data, st)