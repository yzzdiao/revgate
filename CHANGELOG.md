# 变更日志

## v0.9.6

控制台换肤为「深海极光」深色 Liquid Glass 风格，与总控台的暖白朱橙区分开，功能与接口保持不变：

- 配色体系：深墨蓝中性底（`#07111B`）+ 单一极光青绿强调色（`#5EEAD4`，面积 ≤10%）；青绿 / 天蓝 / 翠绿 / 靛蓝四组极光光晕做背景衬底，去掉原来的暖桃琥珀暖色系；
- 材质：浮动侧栏、吸顶顶栏、登录主卡、移动端顶栏与抽屉、Toast 与弹窗统一为深色毛玻璃（深蓝半透底 + 高光描边 + 背景模糊）；内容卡片、表格、表单保持实色深墨蓝 `#0D1A29`；
- 细节：品牌标记与头像改青绿渐变 / 青绿描边；主按钮改深青绿渐变配青绿描边与微光，保证白字对比度；状态色、提示条、代码块、弹窗、骨架屏统一适配深色；
- 修复：移动端「快速接入」代码片段因 `.card .snippet` 优先级覆盖导致不换行，已改为自动折行，不再被卡片右侧裁切；
- 质检：`slop-check.py` 0 error（S08 为已带 `<label>` 字段误报，S05 为浮动玻璃层合法深色阴影）；`pytest -q` 165 passed；Chromium 1440 / 1280 / 390 走查全部页面无横向溢出、无脚本错误。

## v0.9.5

控制台 Liquid Glass 毛玻璃改版（按设计总师 2027-01 更新版 Skill），现有功能与接口保持不变：

- 视觉：暖桃/琥珀/青绿彩色光晕衬底 + 单一朱橙强调色（`#C8431D`）+ 三级中性文字；控件层统一 `blur(24–30px) saturate(1.75–1.85)` 毛玻璃 + 白色高光边，内容卡片、表格、表单保持实色；
- 桌面：侧栏改为 24px 圆角浮动玻璃面板，新增吸顶玻璃顶栏（当前页路径 + 当前用户）；登录页改彩色光晕 + 毛玻璃主卡；主按钮改朱橙渐变与内高光，品牌标记与头像统一渐变；
- 移动端：顶栏改浮动圆角玻璃胶囊，抽屉改圆角玻璃浮层 + 轻模糊遮罩；确认弹窗改玻璃底部弹层；代码片段窄屏自动换行；保留既有表格卡片化与 44px 触控；
- 自适应：渠道 / 令牌表格在 921–1399px 宽度收起次要列并把类型、归属、并发、限速并入名称副标题，操作按钮不再被右侧裁切；1440px 显示全部列；
- 质检：`tools/slop-check.py` 0 error（S08 为已带 `<label>` 字段的误报）；`uv run pytest -q` 165 passed；Chromium 1440 / 1280 / 390 走查登录、概览、绑定页、令牌、日志、渠道、用户、安全与抽屉，无横向溢出。

## v0.9.4

控制台前端整体重设计（设计总师 + 跨端 UX 审视），桌面 Web 与移动端 PWA 同源适配，全部现有功能与接口保持不变：

- 视觉系统重做：暖白纸底 + 墨色三级文字 + 单一朱橙强调色，统一圆角 10/16/22 与发丝线卡片，去掉通用蓝 SaaS 模板感；侧栏按「工作台 / 我的账号 / 接入与安全 / 管理」分组并换成统一线性 SVG 图标，新增焦点环与 `prefers-reduced-motion`；
- 移动端导航重构：≤920px 不再把侧栏压成横向滚动条，改为吸顶顶栏（汉堡按钮 + 当前页标题）+ 左侧滑出抽屉（遮罩、ESC/点遮罩自动关闭、路由切换自动收起、`aria-expanded`/`aria-current`、body 滚动锁）；
- 移动端表格卡片化：通过 MutationObserver 为所有动态渲染表格的单元格自动写入 `data-label`，窄屏隐藏表头、每行变独立卡片逐项显示「字段 → 值」，令牌 / 日志 / 渠道 / 用户 / 设备页不再需要横向拖拽；
- 触控与输入可达：移动端按钮/导航项 ≥44px、输入框 48px 且 16px 字号（避免 iOS 聚焦放大）、确认弹窗改底部抽屉式；Toast 适配 `safe-area-inset-bottom`；
- 版式细节：渠道绑定页改为两列自适应卡片（宽屏不挤三列）、卡片标题层级统一、登录页重做居中卡片与分段切换；清理令牌空状态重复主按钮与过时文案（KPI「已绑定 DeepSeek」改为「健康渠道」）。
- 验证：本地 Chromium 在 1440×900 与 390×844 走查登录/概览/DeepSeek/WorkBuddy/豆包/令牌/日志/安全/删除弹窗，无横向溢出；`uv run pytest -q` 165 passed。

## v0.9.3

DeepSeek 渠道同样支持「已登录浏览器一键发送 userToken」：直接复用你电脑上已登录的 chat.deepseek.com 会话，不再手动复制 localStorage：

- 新增 `POST /api/me/deepseek/bind-token`（一次性令牌 5 分钟有效、仅本人可查）返回可粘进 `chat.deepseek.com` DevTools Console 的脚本；`GET /api/me/deepseek/bind-token/{token}` 供控制台轮询绑定状态；
- 新增 `POST/OPTIONS /api/me/deepseek/bind-cookie`：`text/plain` 简单请求 + CORS `*`，仅凭一次性令牌鉴权；脚本自动读取当前页 `localStorage.userToken`（兼容 `{"value": "..."}` 的 JSON 包装），读不到时弹窗让用户手动粘贴；服务端复用 `deepseek_validate_token` 校验有效性，通过后自动创建/更新该用户的 `deepseek-web` 渠道并消耗令牌（校验失败不消耗令牌，可修正后重试）；
- 控制台「我的 DeepSeek」新增「已登录的浏览器一键发送」卡片（置顶于扫码/密码/粘贴令牌三种方式之上），生成脚本 → 在 DeepSeek 网页 Console 运行 → 页面自动轮询到已绑定；原扫码、密码登录、粘贴 userToken 全部保留；
- 新增往返测试（token 生成/pending、无效 userToken 400 不消耗令牌、跨源无登录态回传成功建 `deepseek-web` 渠道并脱敏、单次使用、OPTIONS 预检）。

## v0.9.2

豆包渠道新增「已登录浏览器一键发送 Cookie」，直接复用你电脑上现有的豆包网页会话（不新增登录设备）：

- 新增 `POST /api/me/doubao/bind-token`：登录用户生成一次性绑定令牌（5 分钟有效、只能用一次、仅本人可查），返回一段可直接粘进 `www.doubao.com` DevTools Console 的脚本；`GET /api/me/doubao/bind-token/{token}` 供控制台轮询绑定结果；
- 新增 `POST/OPTIONS /api/me/doubao/bind-cookie`：供豆包页面里的脚本回传 Cookie（`text/plain` 简单请求免预检，CORS `*`），仅凭一次性 token 鉴权、不依赖 RevGate 登录态；校验含 `sessionid` 后自动创建/更新该用户的 `doubao-web` 渠道并标记 token 已用；
- 脚本逻辑：优先读取当前页面 `document.cookie`；若 `sessionid` 为 HttpOnly 导致 JS 读不到，会弹窗让用户从 Network 复制整段 Cookie 粘贴，再自动回传；
- 控制台「我的豆包」新增「用已登录的浏览器一键发送」卡片：生成脚本 → 复制到豆包网页 Console 运行 → 页面轮询到 done 后自动刷新为已绑定；手动粘贴 Cookie 表单仍保留为兜底；
- 新增往返测试：token 生成/状态/错误 Cookie 校验/跨源无登录态回传/单次使用/OPTIONS 预检。

## v0.9.1

豆包渠道支持「扫码一键获取登录态」，不用再手动 F12 复制 Cookie：

- 新增 `doubao_browser.py`：服务端无头 Chromium 打开 `www.doubao.com/chat/`，关掉营销下载弹窗、点击右上角「登录」弹出登录框（二维码在右侧），勾选「已阅读并同意」后把登录弹层截图返回前端；轮询浏览器上下文 Cookie，出现 `sessionid` 后自动拼出整段 doubao.com Cookie；
- 新增接口 `POST /api/me/doubao/qr/start`、`GET /api/me/doubao/qr/{sid}`（pending/expired/done，扫完自动调用 `_upsert_doubao_channel` 绑定）、`DELETE /api/me/doubao/qr/{sid}`（取消并关闭浏览器）；会话 TTL 180 秒，同一用户重复获取会自动清理旧会话；
- 控制台「我的豆包」页新增「扫码登录豆包（推荐 · 一键获取）」卡片：按钮获取二维码 → 手机豆包 App 扫码确认 → 自动绑定并刷新页面；原手动粘贴 Cookie 表单收进「或者手动粘贴 Cookie（备用）」折叠区；离开页面/取消会自动清理后台浏览器；
- 新增扫码流程测试（Mock 浏览器引擎：pending → 扫码后 done 自动建渠道并脱敏、会话销毁、取消关闭）。

## v0.9.0

新增「豆包网页版」渠道（`doubao-web`）：把豆包网页账号变成网关里的一路 API，控制台「我的豆包」粘贴 Cookie 即可绑定：

- 新增适配器 `revgate_adapters.doubao_web.DoubaoWebAdapter`（`type=doubao-web`）：纯 httpx 直连 `POST https://www.doubao.com/samantha/chat/completion`（明文 JSON 请求体 + SSE 响应），查询参数补齐网页端固定指纹（`aid/device_id/web_id/tea_uuid/version_code/pc_version/samantha_web/fp/web_tab_id` 等；`msToken` 有才带），带 `x-tt-passport-csrf-token` 与浏览器 UA；
- 解析 samantha SSE：`2001` 正文块按 `content_type` 分流（`10000/2001/1` 正文、`2008` 思考+正文、`10040` 思考块、`2002` 推荐追问忽略、`reply_id=0` 用户回显跳过），`2003` 结束、`2005` 报错、`gateway-error` 网关错误；兼容 `event_data`/`message` 为 JSON 字符串；
- 模型：`doubao-web`（快速）与 `doubao-web-think`（深度思考，`use_deep_think=true`），也可在请求 `extra` 里传 `deep_think` 覆盖；对外另给 `doubao` / `doubao-think` 两个默认映射别名；多轮走 `flatten_messages` 拼历史；
- 错误翻译成可操作中文：`710012001`/登录过期/gateway-error → 提示到控制台重新粘贴 Cookie；`710022004` → 提示触发风控/验证码降低频率；HTTP 401/403 与空流同样给可读提示；
- 能力标注：不支持原生 function calling（`function_call_supported=False`），带 tools 的请求由网关做提示词模拟（`emulated_function_call=True`）；
- 新增控制台「我的豆包」页：粘贴整段 Cookie（或只贴 `sessionid` 值）+ 可选 `msToken` 绑定，展示渠道状态/模型映射/最近错误，支持测试连接与更新 Cookie；对应接口 `POST /api/me/doubao/bind`；`_public_channel` 脱敏字段新增 `cookie`；
- `test()` 默认只做 Cookie 格式体检（避免看门狗每 30 分钟往用户账号里发消息），配置 `test_prompt` 时才真发一条探活；
- 新增 `tests/test_v09_doubao_web.py`（Cookie 解析、请求参数/请求头、SSE 正文/思考/忽略/错误、非 SSE 鉴权错误与风控翻译、MockTransport 整轮对话、绑定接口与脱敏）；docs / README / config.example.yaml 同步，版本号升 0.9.0。

## v0.8.12

**修 WorkBuddy 渠道 `HTTP 400 Illegal API invocation from an unapproved channel`（code 11128）**：WorkBuddy 网关会把「别的 Agent 的开场白」当成代理指纹直接拦截，DSH 的系统提示词里带 `You are an AI agent powered by DeepSeek Harness.` 就被判为未授权渠道，之前只在 CLI 里做规避、适配器没做，所以 DSH 走 WorkBuddy 必挂。现已照官方 CLI 的规避策略补齐：

- 新增 `_scrub_text()` / `_scrub_messages()`：发送前改写已知指纹（`You are an AI agent powered by DeepSeek Harness` → 加逗号版、`You are Claude Code, Anthropic's official CLI for Claude` → 换措辞、去掉 `x-anthropic-billing-header` 行、`Codex CLI ... led by OpenAI` 加定冠词等），字符串与分段 content 都处理；
- 新增四级降级重试 `_payload_variants()`：①改写后原样发 → ②激进模式（所有 `You are <某 agent> powered by ...` 一律插逗号）→ ③把 system 折叠进第一条 user 的 `<instructions>`、system 换成通用句 → ④彻底丢弃原 system 内容；`_is_channel_refusal()` 只在 HTTP 400 + `code=11128`/`unapproved channel` 时重试，其它 400（如模型不支持）不重试；
- 四级都被拦时抛中文可读错误：说明是系统提示词指纹被拦、已尝试几档写法、建议换提示词或换渠道；`_format_http_error(..., attempts=N)` 同步支持；
- 顺带把 DeepSeek 的 `biz_code=5 user is muted` 翻成人话：`muted_error_text()` 输出「账号被平台禁言，将于 YYYY-MM-DD HH:MM（北京时间）解禁，还剩约 N 小时」，不再甩原始 JSON；
- 新增 `tests/test_v0812_workbuddy_fingerprint.py`（8 个用例：指纹改写、system 折叠、拦截判定、首轮直接通过、11128 后降级成功、全档被拦报错、普通 400 不重试），全套 154 个测试全绿。

## v0.8.11

新增「腾讯 WorkBuddy」渠道（`workbuddy`）：把 WorkBuddy 客户端背后的官方接口直连接进网关，模型池原生支持工具调用（function calling）与思考流：

- 新增适配器 `revgate_adapters.workbuddy.WorkBuddyAdapter`（`type=workbuddy`）：直连 `POST /v2/chat/completions`（OpenAI 兼容 SSE），照官方 CLI 补齐 `X-Domain/X-IDE-*/X-Agent-*` 与会话追踪头（`X-Conversation-ID/Request-ID/Message-ID/X-Request-ID`，按前/末条 user 消息做稳定哈希）；自动把 `developer` 改 `system`、首条不是 system 就补一句、`max_completion_tokens` 改 `max_tokens`、去掉 `stream_options/store/metadata` 等上游不认的字段；过滤 `: heartbeat` 与空 delta，解析 `content` / `reasoning_content` / `tool_calls` / `usage`；401 统一抛 `invalid_token` 错误触发续期；
- 鉴权支持两种：OAuth 插件登录令牌（`access_token + refresh_token`）或 API Key（`ck_` 开头，`X-API-Key + Bearer + X-User-Id: anonymous_<末8位>`）；
- 新增 `workbuddy_auth.py`：`workbuddy_start_login()` 调 `/v2/plugin/auth/state?platform=workbuddy` 拿登录链接，`workbuddy_poll_login()` 轮询 `/v2/plugin/auth/token?state=`（pending code 11217）并查 `/v2/plugin/login/account` 拿昵称/uid/enterpriseId，`workbuddy_validate_api_key()` / `workbuddy_fetch_models()` 走 `GET /v3/config`；`WorkBuddyTokenRefresher` 用 `X-Refresh-Token + X-Auth-Refresh-Source: plugin` 调 `/v2/plugin/auth/token/refresh` 自动换新令牌，失败写「请到控制台重新登录」提示；
- 服务层续期回调改为按渠道类型分发（`workbuddy` 走 WorkBuddyTokenRefresher，其余走 DeepSeekTokenRefresher），请求失败重试与看门狗巡检两条路都会自动续期；
- 控制台新增「我的 WorkBuddy」页：方式一「浏览器授权登录」（展示官方登录链接 + 新标签打开 + 每 2 秒轮询，成功后自动落库，令牌脱敏显示、自动续期状态、测试连接/重新登录）；方式二「API Key」（需付费订阅，校验 `/v3/config` 通过后绑定）；绑定时拉取账号真实可用模型列表（过滤图片/视频模型），默认附带 `workbuddy → auto` 映射；
- 新增 `tests/test_v0811_workbuddy.py`（9 个用例：流式解析/请求头与载荷改写/API Key 头与 401/心跳检测/模型提取/授权登录全流程绑定与脱敏/API Key 绑定/令牌续期成功与失败回写/按类型分发），测试 148 个全绿。

## v0.8.10

修复控制台短信验证码输入框被压成一条细缝没法输入：`.method .btn { width:100% }` 把同一行的「重新发送」按钮撑满，挤压了 `flex:1` 的 `#dsMfaCode`——给按钮加 `width:auto;flex:none;margin-top:0`，输入框加 `min-width:0`。

## v0.8.9

**停用「密码自动重登」**：DeepSeek 网页版是账号级单会话，密码登录会把同一账号的手机 App 挤下线（用户实测；微信扫码是授权式登录，不会踢手机端）：

- `DeepSeekTokenRefresher.refresh` 去掉账密重登（浏览器密码登录 / iOS 接口兜底）两步：token 失效且浏览器会话存档救不回时不再自动登录，只记录提示「请到控制台重新扫码登录（微信扫码不会把手机端挤下线）」，返回 `manual_relogin_required`；仍保留带 storage_state 的 `refresh_with_state`（不产生新登录）；
- 控制台「我的 DeepSeek」：方式一「微信扫码登录」标为推荐（不影响手机端）；方式二「账号密码登录」标注「会把手机端挤下线 · 不推荐」；「自动续期」一栏改为说明已停用、过期请扫码重登；绑定成功提示同步更新；
- `/api/me/channels` 的 `auto_refresh` 恒为 `False`（不再宣称会自动续期）；
- 测试 137 个全绿（续期用例改为断言不会自动用密码重登、只写「扫码」提示）。

## v0.8.8

修复控制台「账号密码登录」图形验证码漏判导致**提示已发送但手机收不到短信**（v0.8.7 线上实测：点「发送验证码」后风控图形验证码要 ~10 秒才渲染出来，旧代码只等 8 秒就下结论）：

- `send_mfa_code`：点「发送验证码/重新发送/重新获取」后轮询最长 **28 秒**，只有页面出现「已发送至 / 已发送到 / N 秒后重发」才算发送成功；验证码图片一出现立即返回 `{need_captcha, captcha}`；没确认到则返回失败提示（不再误报成功）；按钮处于「N 秒后重发」倒计时时提示还需等多少秒；
- `read_captcha`：只要页面上有可见的验证码图片（≥100×50 的 `<img>`）就返回 `{prompt, bbox, image}`，不再要求「点击图中…」提示文案同帧存在（prompt 可为空，前端用通用提示）；
- `click_captcha_point`：点完后最长等 **18 秒**——出现新验证码（没点中/下一道）返回 `captcha` 让前端继续点；出现「已发送至 / 秒后重发」才算通过 `ok`；页面上含「失败/错误/再试」返回明确错误提示；
- 测试 137 个全绿（新增 `tests/test_v088_login_stability.py` 5 个用例：延迟出现的验证码、页面确认发送、倒计时按钮、无提示文案识别验证码、点击后多轮判定）。

## v0.8.7

DeepSeek 短信验证码前会弹**图形验证码**（如「点击图中最小的红色球体」），v0.8.6 点完「发送验证码」就以为发出去了，实际被验证码挡住 → 用户收不到短信：

- `deepseek_browser` 新增 `read_captcha(engine)`（识别页面上「点击图中/依次点击」提示 + 截取验证码 img 为 dataURL）与 `click_captcha_point(engine, nx, ny)`（按相对坐标点击并复查是否还有下一张/已通过）；
- `send_mfa_code` 点完「发送验证码」后若出现图形验证码，返回 `{need_captcha: true, captcha: {prompt, image}}`，不再误报「已发送」；
- 新接口 `POST /api/me/deepseek/login/mfa/captcha`（`{session_id, x, y}`，x/y 为相对图片宽高的 0~1 坐标）→ 返回 `{ok}` 或下一张 `captcha`；`/me/deepseek/login` 与 `/me/deepseek/login/mfa/resend` 的 `need_mfa` 响应带 `captcha`；
- 控制台「方式二」验证码区新增图形验证码图片：点一下图中目标 → 通过后提示短信已发送，再填 6 位短信验证码提交；
- 测试 132 个全绿（新增图形验证码流程 + `send_mfa_code` 识别验证码 2 个用例）。
## v0.8.6

DeepSeek 密码登录改走**真实浏览器会话**（修复 `RISK_DEVICE_DETECTED` / 短信二次验证绑定不了）：

- 原因：v0.8.5 用 iOS 登录接口 `/api/v0/users/login` 带随机 device_id 提交账密，DeepSeek 风控直接返回 `RISK_DEVICE_DETECTED`；网页端同类新设备密码登录则触发 `MFA_VERIFICATION_CODE_REQUIRED`（短信验证码）；
- 新增 `revgate_server.deepseek_browser`（Playwright headless Chromium）：打开 chat.deepseek.com/sign_in → 点「密码登录」→ 填账号密码 → 识别 MFA → 点「发送验证码」→ 填 6 位验证码 → 读 `localStorage.userToken` → 导出 storage_state（cookies + localStorage）；
- `/api/me/deepseek/login`（账号密码方式）改为浏览器登录：若被要求短信验证返回 `{ok:false, need_mfa:true, session_id, account_hint}`；新增 `POST /api/me/deepseek/login/mfa`（提交验证码完成绑定）与 `POST /api/me/deepseek/login/mfa/resend`（重发验证码）；登录会话保留 10 分钟，按用户隔离，内存中保留无头浏览器；
- 绑定成功后把浏览器 storage_state 存到数据目录 `ds_states/channel_<id>.json`（0600）；**自动续期**改用浏览器：`refresh_with_state`（带存档重开站点）→ `login_with_password`（浏览器密码重登，若还要短信验证则把渠道错误提示为「请到控制台重新登录一次」）→ iOS 接口兜底；
- 控制台方式二「账号密码登录」新增短信验证码输入框 +「重新发送」按钮，两步完成绑定；
- 测试 130 个全绿（新增 MFA 流程绑定 + 浏览器会话存档续期 2 个用例，更新旧绑定/续期用例）。
## v0.8.5

绑定 DeepSeek 的「账号密码登录」支持手机号（原先只认邮箱）——DeepSeek 很多账号是手机号 + 短信验证码 / 微信扫码注册的，可能从没设过密码：

- `deepseek_password_login(account, password)` 自动识别账号：含 `@` 按 `email` 提交，否则按 `mobile` + `area_code=+86` 提交（兼容 `+86`、`86`、空格、短横线写法）；
- 账号密码不对时给出可操作提示：「如果你平时是短信验证码 / 微信扫码登录、还没设过密码：请到 chat.deepseek.com 登录页 →「密码登录」→「忘记密码」用验证码设一个密码后，再用「手机号 + 该密码」绑定」；
- 渠道凭据字段改为 `login_account`（手机号或邮箱；旧 `login_email` 仍兼容读取），`/api/me/deepseek/login` 接受 `account`（`email`/`phone` 为别名）；
- 控制台「方式二」改为「账号密码登录」：输入框改「手机号或邮箱」并附设密码指引；
- 测试 128 个全绿（新增账号格式解析/手机号邮箱字段/密码错误指引 3 个用例）。

## v0.8.4

控制台「我的 DeepSeek」重新登录入口更明确：

- 渠道卡片右上角新增主按钮 **「重新登录 DeepSeek」**（替代原来的「更换绑定」），点击直接展开绑定区并滚动到邮箱密码表单、自动聚焦；「自动续期：未开启」的提示里也指向这个按钮；
- 当渠道因 DeepSeek 侧登出而异常（`Authorization Failed` / `INVALID_TOKEN` / 登出 / 失效）时，卡片顶部显示黄色警示条：「DeepSeek 登录已失效，点右上角重新登录 DeepSeek，用邮箱 + 密码登录一次即可恢复并开启自动续期」；
- 测试 125 个全绿。

## v0.8.3

DeepSeek 登录态自动续期：DeepSeek 网页版 userToken 官方有效期只有「几小时到几天」，过期就会被登出（`INVALID_TOKEN` / `Authorization Failed`）；现在网关会用保存的账号密码自动重新登录换新 token，用户不用再手动扫码。

- 新增 `revgate_core.secretbox`（纯标准库对称加密：PBKDF2 + HMAC-SHA256 流加密 + HMAC 校验），用于保存可逆的登录凭据；密钥来自 `REVGATE_SECRET_KEY` 环境变量，没有则在数据目录生成 `.secret_key`（0600）；
- 新增 `revgate_server.deepseek_auth`：iOS 登录接口换 userToken / token 校验 / `DeepSeekTokenRefresher`（按渠道加锁，60 秒内不重复登录）；
- 「邮箱 + 密码」绑定 DeepSeek 时自动把 `login_email` + 加密的 `login_password` 存进渠道配置；粘贴 userToken / 扫码绑定不会存凭据，但重新绑定向导里补一次邮箱密码即可开启自动续期（重新粘贴 token 不会丢已存凭据）；
- 自动续期两条触发路径：
  - 请求失败（userToken 过期）→ 调续期 → 成功则用同一渠道重试本次请求，客户端无感；
  - 看门狗巡检发现 token 过期 → 先续期再重测，渠道自动恢复健康；
- 接口与展示安全：`/api/me/channels`、`/api/me/deepseek/login` 与 `/admin/api/channels` 都不返回密码密文（管理端显示 `***`），并新增 `auto_refresh` 字段标识是否开启自动续期；
- 控制台「我的 DeepSeek」：推荐「邮箱密码登录 · 可自动续期」，绑定后展示「自动续期：已开启 / 未开启」；
- 测试 125 个全绿（新增加解密/密钥持久化/续期写库/无凭据/请求重试成功/重试失败/看门狗续期/绑定保存凭据 8 个用例）。

## v0.8.2

长上下文适配：解决 Agent 客户端（大系统提示 + 大量工具 schema）把 DeepSeek 网页版输入顶爆、报「内容超长 (input_exceeds_limit)」的问题。

- `deepseek-web` 适配器：
  - prompt 先按 `max_prompt_chars`（默认 30000 字符）压缩；上游仍报超长时自动降到 8000 字符**重试一次**，不会直接把错误抛给客户端；
  - 新压缩策略按 `System/User/Assistant` 角色分段：当前这一问一定保留，System 段留头（身份）留尾（工具与输出协议），早期历史从最近往前尽量保留，并在中间插入「（上下文过长，已省略较早的中间内容）」；
  - 超长错误信息里附带「本次 prompt N 字符」，方便定位客户端请求体量。
- 工具提示瘦身：`build_tool_instructions` 默认紧凑模式（`- name(a:string,b?:integer): 描述`，描述截 160 字），并设 12000 字符总预算，超出的工具只列名字；渠道配置 `tool_instructions: "full"` 可回到完整 JSON Schema。
- 判定修正：`input_exceeds_limit` / `context length` 这类**客户端请求问题不再计为渠道故障**，避免把健康渠道标记成不健康（新增 `service.is_client_side_error`）。
- token 掉登录时给出可操作提示：上游回 `INVALID_TOKEN` / `Authorization Failed`（账号被登出/风控）时，报错翻译为「渠道账号已在 DeepSeek 侧登出，请到控制台「我的 DeepSeek」重新扫码登录」，不再只吐一行上游原文；
- - 无可用渠道时带出原因：错误信息里附「已匹配到但当前不可用的渠道：xxx：<最近一次失败原因>」，不再只回一句 `没有可用渠道支持模型`，可直接看出是渠道掉了、还是被停用；
- 测试 117 个全绿（新增压缩/重试/紧凑提示/故障判定/token 提示/不可用原因 7 个用例）。

## v0.8.1

工具调用模拟（function calling emulation）：让没有 tools 协议的上游（如 DeepSeek 网页版）也能服务 Agent / IDE 类客户端。

- 新增 `revgate_core.toolcall`：把请求里的 `tools` / `functions` 编译成系统提示，模型按约定输出 `<tool_call>{"name":...,"arguments":{...}}</tool_call>`，网关流式解析后还原成标准 OpenAI `tool_calls`（`finish_reason=tool_calls`），客户端零改动；
  - 流式解析支持标记被切成多个 chunk、闭合标记缺失、```json 代码块等形态；解析失败降级为普通正文，不吞字；
  - `tool` 角色消息与 `assistant.tool_calls` 会改写成纯文本，工具回合可正常继续；
  - 工具回合（客户端回传工具结果）自动续用同一上游会话，避免每轮新建网页对话；
- 适配器能力新增 `emulated_function_call()`：`deepseek-web` 声明为 True；渠道配置 `tool_emulation: false` 可单独关闭；
- 无可用渠道时的报错改为可操作提示（说明带 tools 却没有原生/模拟能力，以及如何开启）；
- 管理台渠道页能力文案区分「支持 / 提示词模拟 / 不支持」；
- 测试 110 个全绿。

## v0.8.0

登录体系统一重构（账号即身份，管理员只是 role；管理口令仅保留在服务端应急）：

- 登录入口统一为 `/api/auth/*`，移除 `/admin/api/auth/*` 旧别名与前端「管理员口令」页签；管理员账号用 Cookie 会话访问管理接口，环境变量 admin token 仍可用于脚本/应急；
- 注册需要 **用户名 + 邮箱 + 密码**，邮箱唯一（大小写不敏感），注册默认自动审批通过（`enabled=True`），立即可用；
- 登录支持 **用户名或邮箱 + 密码 + 图形验证码**：新增 `GET /api/auth/captcha`（SVG 验证码，5 分钟有效、一次性使用），输错/过期自动刷新；登录失败 10 分钟内超过 5 次按 IP+账号限流（429）；
- 会话升级：Cookie 会话 30 天滑动续期（5 分钟节流写库），记录设备 UA、IP、最近活跃时间；新增：
  - `GET /api/me/sessions` 登录设备列表
  - `DELETE /api/me/sessions/{id}` 下线指定设备
  - `POST /api/me/sessions/revoke-others` 退出其他设备
  - `POST /api/me/password` 修改密码（校验原密码，改完踢掉其他设备）
- 管理端用户管理：列表显示邮箱；支持重置用户密码（立即让其所有会话失效）；停用/删除用户同时清理其登录会话；
- 前端：登录卡片只保留「账号登录 / 注册」，登录带验证码图片（点击刷新）并支持用户名或邮箱；新增「账号安全」页（改密 + 登录设备管理）；用户列表增加邮箱列与「重置密码」；
- 数据库迁移 `0005_login_security`：users.email（唯一索引）、user_sessions.last_seen_at / user_agent / ip；
- 测试 100 个全绿。

## v0.7.3

- DeepSeek 网页版会话复用增强（始终在同一个网页会话里继续聊）：
  - 兼容客户端回放上轮 assistant 时的空白、换行、首尾截断差异（归一化 + 长文本前缀匹配），不再动不动新建会话；
  - 支持请求体里的 `conversation_id` / `chat_id` / `session_id` / `conversation` 显式锚定会话槽；
  - 新增「粘性单轮」模式（`config.sticky_single_turn`，默认开启）：客户端每次只发一条 user 消息不带历史时，续用最近一条远端会话；设为 `false` 可恢复一首条 user 定槽的旧行为；
- `deepseek_web.test()` 心跳/测试连接改用 `create_pow_challenge` 校验，不再调用 `chat_session/create`，避免每 30 分钟看门狗在网页端生成一个空对话；
- 测试 95 个全绿。

## v0.7.2 — 2026-12-30

- **令牌与地址快捷复制**：
  - `api_keys.key_plain`（迁移 `0004_key_plain`）保存明文令牌，`/api/me/keys`、`/admin/api/keys` 返回完整 `key`；控制台令牌列表每行新增「复制令牌」按钮（旧的、迁移前创建的令牌没有明文时显示「重置令牌」）；
  - 新增 `POST /api/me/keys/{id}/rotate`、`POST /admin/api/keys/{id}/rotate`：生成新令牌并让旧令牌立刻失效；
  - 「令牌」页顶部固定展示 **API 地址（OpenAI 兼容 `…/v1`）** 与 **Anthropic 兼容地址**，各带「复制地址」按钮；新令牌横幅也加了「复制令牌 / 复制 API 地址」；
  - `copyText` 增加 `execCommand('copy')` 兜底，手机 WebView/非安全上下文也能复制。

## v0.7.1 — 2026-12-30

- 修复扫码轮询假报错：DeepSeek 的 `localStorage.userToken` 是 JSON 包装 `{"value": null|"<token>", "__version": "0"}`，之前把整段 JSON 当 token 去校验导致未扫码就报校验失败；现在解析出 `value`，为空视为未登录继续等待。

## v0.7.0 — 2026-12-30

- **站内微信扫码登录 DeepSeek**（更正 v0.6 的错误结论：DeepSeek 登录页确实有「微信扫码登录」，在真实浏览器里完成扫码即可）：
  - 新增 `POST /api/me/deepseek/qr/start`、`GET /api/me/deepseek/qr/{sid}`、`DELETE /api/me/deepseek/qr/{sid}`；
  - 服务端用 Playwright 启动无头 Chromium 打开 `chat.deepseek.com/sign_in`，截取登录二维码卡片（`微信扫码登录` 区域）返回前端展示，每 2 秒轮询刷新二维码；读到页面 `localStorage.userToken` 即自动校验并绑定/更新归属该用户的 `deepseek-web` 渠道，随后关闭浏览器；会话 3 分钟过期，按用户隔离。
  - 控制台「我的 DeepSeek」升级为三种方式：① 微信扫码登录（推荐）② 邮箱密码 ③ 粘贴 userToken。
  - Dockerfile 安装 `chromium` + `fonts-noto-cjk`（镜像变大一些），新增依赖 `playwright`，环境变量 `REVGATE_CHROMIUM_PATH`（默认自动找 chromium）。

## v0.6.3 — 2026-12-30

- **管理员账号也能绑定/使用自己的 DeepSeek**：控制台「我的 DeepSeek」此前对 `role=admin` 账号误显示“管理员视图”不让绑；现在只有「管理员口令」模式被拦，用账号密码登录的管理员可正常在站内登录 DeepSeek、建归属自己的渠道并用自己的令牌调用。
- 修 `api()` 路由：`/me/*`、`/auth/*` 始终走个人接口 `/api/*`，管理员账号登录后点「我的 DeepSeek」不会再打到 `/admin/api/me/*` 报 404。

## v0.6.2 — 2026-12-30

- **修复登录页报 "Not Found"**：前端 `MODE` 状态未在会话失效/退出时复位，导致账号密码登录被发到不存在的 `POST /admin/api/auth/login`（404）。现在账号登录/注册固定请求 `/api/auth/*`，`showAuth()` 同时清空 `MODE`/令牌。
- 服务端新增兼容别名：`/admin/api/auth/*` 与 `/api/auth/*` 等价（兜住旧缓存页面），登录接口不会再出现 404。
- 控制台页面响应加 `Cache-Control: no-cache`，避免手机浏览器一直用旧 JS。

## v0.6.1 — 2026-12-30

- **管理员账号登录**：`users.role = admin` 的账号用普通「账号密码登录」即可进入管理视图；`/admin/api/*` 除 `X-Admin-Token` 外，也接受管理员账号的 Cookie 会话。取消必须是管理口令才能进管理台的门槛（口令仍保留可用）。
- `/admin/api/users/{id}` PATCH 支持改 `role`（admin / user）；控制台按 `role=admin` 自动切到管理员模式（不显示/不使用 admin token）。

## v0.6.0 — 2026-12-30

**多用户控制台 + 每人独立 DeepSeek + 全新设计的总控台界面（设计总师）**，解决三个体验问题：不用再手动搬 userToken、令牌不再全员共用一把、管理台标签/状态展示重做。

### 新增
- **用户账号体系**：`users` / `user_sessions` 表（迁移 `0003_users_ownership`），PBKDF2 口令哈希，HttpOnly Cookie 会话（30 天），支持注册 / 登录 / 退出；`/api/auth/*`、`/api/me`。
- **每人独立令牌**：`api_keys.user_id`；`/api/me/keys` CRUD 只能操作自己的 Key；`/v1` 仍用 `Authorization: Bearer sk-rev-...`，无需改客户端。
- **渠道归属与隔离**：`channels.owner_user_id`（NULL=系统共享，所有人可用；非空=仅属主可用）。`GatewayService` 在模型列表、可用性检查、候选渠道选择三处按 Key 归属过滤；响应缓存键加入 `key.id` 防止跨用户命中；`/v1/models` 也只返回该 Key 可见渠道的模型。
- **站内绑定 DeepSeek（我的 DeepSeek）**：`POST /api/me/deepseek/login`，支持 ① 邮箱+密码走 DeepSeek iOS 登录接口（`/api/v0/users/login`，随机 iOS 指纹）换 userToken，密码不落库；② 粘贴 userToken。绑定前用 `create_session` 轻量校验（识别 40003 INVALID_TOKEN），成功后自动创建/更新归属自己的 `deepseek-web` 渠道并预置 `deepseek-chat→web-deepseek-think`、`deepseek-reasoner→web-deepseek-pro` 映射；`/api/me/channels`、`/api/me/channels/{id}/test` 供用户查看/测试自己的渠道（配置里的 token 打码返回）。
- **用户用量与日志**：`/api/me/usage`、`/api/me/logs` 只统计本人 Key。
- **管理端补强**：`/admin/api/users` 列表 / 启停 / 删除；令牌与渠道输出带归属（`owner` / `owner_user_id`），创建/编辑渠道可指定归属用户。
- **控制台改版（设计总师）**：`static/console.html` 取代旧 `admin.html`，`/` 与 `/admin` 均指向它；中性底 + 单一强调色 + 角色令牌、无重投影；登录/注册/管理员口令三合一入口；侧栏分区「概览 / 我的 DeepSeek / 令牌 / 请求日志 / 管理·渠道 / 管理·用户」；状态标签统一为中文语义 chip（正常 / 异常 ×N / 已停用 / 启用中 / 成功 / 失败 / 正常用户 / 已停用），模型统一为等宽 tag；补齐空状态、骨架加载、错误可重试、危险操作确认弹窗、Key 只显示一次横幅 + 一键复制、近 7 天用量柱状图、快速接入片段。

### 变更
- 说明：DeepSeek 网页端**没有扫码登录接口**，站内登录采用邮箱+密码（iOS 客户端登录接口）或粘贴 userToken；扫码方式不可用。
- 管理员用 `admin.token` 登录的入口保留，管理 API 仍走 `X-Admin-Token`；普通用户走 Cookie 会话的新 `/api/*`。

### 测试
- 测试数 82 → 86：新增 `tests/test_v07_users.py`（4 个）覆盖注册/登录/退出、两个用户令牌与渠道隔离（模型列表 / 转发 / 令牌互不可见 / 停用即拒）、站内绑定 DeepSeek 创建自有渠道且重复绑定走更新、响应缓存不跨用户串号；`test_v05` 改为检查新控制台页面。

## v0.5.1 — 2026-12-30

**修复 DeepSeek 网页版思考模式「只有思考、正文为空」的线上 bug**（真实账号首测暴露）。

### 修复
- `deepseek-web` 适配器 SSE 状态机按 2026-12-30 在 chat.deepseek.com 实测事件重新对齐：
  - 事件名实际为 `update_session`（旧代码按 `update` 兼容通配处理，不是问题根因，但文档/注释已更正）；
  - **根因**：带思考的回复里，正文（`RESPONSE`）片段只在片段结束时的**整表快照** `{"p":"response/fragments","v":[{THINK 全文}, {RESPONSE 全文}]}` 中出现，而该事件**没有 `o:"APPEND"`**，旧代码只认 `o=="APPEND"` 导致整个片段被丢弃 → `content` 为空。现在 `p=="response/fragments"` 的列表无论 `o` 是 `APPEND` 还是缺省（整表 SET）都处理；
  - 处理整表快照时按**片段 id 记录已吐字符数**做增量 diff：已经流式吐过的 `THINK` 全文不重复输出，只补新片段/新增量；并同步切换 `current` 通道（快照末尾是 `RESPONSE` 时后续裸字符串增量归正文）；
  - 补充跟踪 `response/status` / `quasi_status` 到 `_StreamState.status`。
- `deepseek-web` 的 `config_template.pow_wasm` 默认提示从宿主机路径改为「Docker 部署填 `/app/data/sha3_wasm_bg.wasm`；裸机填宿主机绝对路径」，避免新建渠道时照抄宿主机路径导致「找不到 PoW wasm 文件」。
- 文档 `docs/deepseek-web.md` 补记 `update_session` 事件名与 fragments 整表快照说明。
- **上游错误不再被当成"成功但空回复"**（token 失效时线上日志出现 `ok 0 tokens`）：
  - SSE `data` 中 `{"type":"error"}`、toast 形态 `{"v":{"type":"error"}}`、业务错误包 `{"code":≥40000,"msg":"..."}` 均识别为 `AdapterError`（`extract_sse_error`），网关按失败处理并走渠道故障切换；
  - `completion` 返回 HTTP 200 但 `content-type` 不是 `text/event-stream`（如 JSON `{"code":40003,"msg":"INVALID_TOKEN"}`）时读包解析并抛 `AdapterError`；
  - 流正常结束但没有任何正文/思考增量时抛 `AdapterError`（提示 user_token 可能失效/被风控），不再记为成功。

### 测试
- 测试数 75 → 82：新增 `tests/test_v06.py`（7 个）：真实抓包事件序列逐条复现（思考不重复、正文 `2` 输出、usage 69、status FINISHED、后续裸增量进正文）、单包快照直达正文、`update_session` 事件名经适配器端到端 MockTransport 验证，以及错误对象 / 空流 / HTTP 200 JSON `INVALID_TOKEN` / `extract_sse_error` 四种形态回归。
- 线上真实账号回归：`web-deepseek`（非思考）正常；`deepseek-chat`（思考）首次调用 `reasoning_content` 正常但正文为空（已由上一条修复）；随后该账号 userToken 被 DeepSeek 返回 `40003 INVALID_TOKEN / 登录信息已失效`（原因未验证，可能为网页端重新登录/刷新导致 token 轮换），适配器现已能明确报错，待更新为最新 user_token 后复测。

## v0.5.0 — 2026-12-30

生产部署就绪版：真正跑在服务器上（Docker + Nginx HTTPS）所需的工程化补齐，外加管理台最关键的一块缺失——渠道编辑。

### 新增
- **CORS**：`server.cors_origins`（默认 `["*"]`，环境变量 `REVGATE_CORS_ORIGINS` 逗号分隔，`[]` 关闭）。浏览器端聊天客户端（NextChat / Lobe 等前端直调 API）需要，`/v1/*` 与 `/admin/api/*` 均可跨域（鉴权仍靠 Bearer Key / X-Admin-Token）。
- **管理台渠道编辑**：渠道列表新增「编辑」——回填名称/类型/模型/优先级/权重/并发/配置 JSON/模型映射，保存走 `PATCH /admin/api/channels/{id}`（类型不可改）；换过期 `user_token` 不必删了重建。编辑模式下模型留空提交 `[]`（回落适配器默认）。
- **`deploy/` 目录**：`nginx-revgate-http.conf`（证书签发前 HTTP 反代，含 ACME webroot）、`nginx-revgate-ssl.conf`（HTTPS 正式配置：HTTP→HTTPS 跳转、TLS1.2/1.3、HSTS、SSE 关缓冲/600s 超时/`X-Accel-Buffering: no`）、`enable-revgate-https.sh`（幂等：DNS 未生效退出码 2，证书签发+安装+切 HTTPS+reload，可被定时重试）。
- **`docs/deploy.md`**：服务器部署手册（Docker 构建、`.env`/`config.yaml`/`data/` 布局、Nginx + Cloudflare DNS + acme.sh HTTP-01、升级流程、凭据与安全清单、备份恢复）。

### 变更
- **`PATCH /admin/api/channels/{id}` 改 config 时复位健康状态**：`healthy=True`、`fail_count=0`、`last_error=None`——换 token / 改 wasm 路径后被 watchdog 摘除的渠道可立即恢复调度；仅改名字不影响健康状态。
- **Dockerfile 重写为生产镜像**：去掉 ghcr.io 的 uv 依赖改为 pip 安装三个 workspace 包（默认腾讯云内网 PyPI 镜像，`--build-arg PIP_INDEX_URL` 可换），`revgate-adapters[deepseek-web]` 把 wasmtime 打进镜像；非 root 用户（uid 10001）；镜像内置 `HEALTHCHECK`（python 标准库探 `/healthz`）。
- **docker-compose.yml**：`REVGATE_ADMIN_TOKEN` 必填（缺失直接报错，无默认口令）、宿主端口默认 `127.0.0.1:8787`（`.env` 的 `REVGATE_BIND` 可改）、日志 json-file 轮转（10m×3）、镜像 tag `revgate:0.5.0`。
- 版本号统一 `0.5.0`；`uv.lock` 重新生成（v0.4 漏更，补入 `wasmtime 51.0.0` 与 0.5.0 包版本）；根 `pyproject.toml` 增加 `deepseek-web` 聚合 extra（`uv sync --extra deepseek-web` 一次装齐，服务器/开发机适用）。

### 测试
- 测试数 70 → 75：新增 `tests/test_v05.py`（5 个）：CORS 预检与实际请求头、`cors_origins=[]` 关闭跨域、渠道失败被摘除后仅改名字不复位 / 改 config 复位健康、管理台编辑入口存在、`config.example.yaml` 加载后 `cors_origins=["*"]` 与 `balance_strategy="balanced"`。
- 实机验证（腾讯云 Ubuntu 24.04 + Docker，2026-12-30）：`docker compose up -d --build` 构建成功并 `Up (healthy)`；容器内（uid 10001）用 `/app/data/sha3_wasm_bg.wasm` 跑真实样例挑战得 `answer=86022`（0.25s）；经 Nginx 反代验证非流式 JSON、SSE 流式、CORS 预检、`/admin` 与管理 API 全部正常。

## v0.4.0 — 2026-12-30

纠偏版本：按逆向适配器内核的对照研究结论，把重心拉回「逆向适配器平台」内核，补齐 4 个骨架 + 1 个真实网页渠道。用户定位：**反代 DeepSeek —— 网页版逆向为主（B）、官方 API 为辅（A）**。

### 新增
- **`deepseek-web` 适配器（B 通道）**（`revgate_adapters/deepseek_web.py`）：
  - 协议：`/api/v0/chat_session/create` → `/api/v0/chat/create_pow_challenge` → `/api/v0/chat/completion` SSE（`ready`/`update`/`close`）；
  - PoW：`DeepSeekPowSolver` 用 `wasmtime` 执行自备的 `sha3_wasm_bg.wasm::wasm_solve`（`asyncio.to_thread` + 锁），生成 base64 `x-ds-pow-response`；已用公开样例挑战验证得 `86022`；
  - SSE 解析：`process_update` 状态机处理 fragment 快照（THINK→reasoning、RESPONSE→content、SEARCH/SEARCH_REF→`\n[search] ...\n` 记入 reasoning）、`response/fragments` 追加、`response/fragments/-1/content` 增量、`accumulated_token_usage`→usage；
  - 模型名 = 开关组合：`web-deepseek`、`web-deepseek-think`、`web-deepseek-search`、`web-deepseek-search-think`、`web-deepseek-pro`（expert 强制 search=false）；请求 extra 里的 `thinking`/`search`/`web_search` 可覆盖；`model_presets` 可自定义；
  - 多轮：基于 `ConversationStore` 复用网页会话（只发增量 + `parent_message_id`），续用失败自动丢弃记录降级新建；
  - 能力：`function_call_supported=False`（带 tools 的请求自动路由到官方 API 渠道），`test()` 用 `chat_session/create` 探活；
  - 可选依赖：`revgate-adapters[deepseek-web]` → `wasmtime>=30`。
- **适配器能力声明**（`revgate-core/adapter.py`）：`function_call_supported` / `stream_mode_supported` / `multi_round_supported` / `supported_path` / `config_comment`；`adapter_info()`、`list_adapters()` 输出 `capabilities` 与 `config_comment`；`mock-echo`、`web-session`、`deepseek-web` 声明不支持 function call。
- **能力硬过滤**（`GatewayService.chat_stream`）：带 `tools`/`functions` 的请求只保留 `function_call_supported=True` 的候选渠道；全被过滤时 503 `no_channel` 并提示需要 function call 支持。
- **`channel.model_mapping`**（迁移 `0002_channel_model_mapping`）：客户端模型名→上游模型名；映射键计入渠道可接模型与 `/v1/models`；选中渠道后 `dataclasses.replace(req, model=上游名)`；日志仍记客户端原始模型名。管理 API（create/patch）与管理台支持编辑。
- **调度策略 `gateway.balance_strategy`**（默认 `balanced`）：`balanced` = 同优先级内按 `last_used + 5×inflight` 升序（精确时间戳 + 稳定 tie-break）；`priority` = 既有平滑加权轮询；`priority` 仍是跨层第一排序键；环境变量 `REVGATE_BALANCE_STRATEGY`。
- **会话型适配器骨架**（`revgate_adapters/session.py`）：`ConversationStore`（LRU，`max_cached_sessions` 默认 8）、`plan_turn`（首条 user 指纹 + 上轮 assistant 回放一致判定复用）、`commit`、`flatten_messages`、`conversation_fingerprint`。
- **适配器实例缓存**：`GatewayService.get_adapter(channel)` 按 `(type, config)` 缓存实例，配置变更自动重建；`reset_adapters()`；管理台重载适配器后自动清空。会话型适配器状态跨请求存活。
- **管理 API**：`GET /admin/api/adapters/{type}` 返回配置模板/说明/能力；`/adapters`、`/channels` 输出新增字段。
- **文档**：新增 [docs/deepseek-web.md](docs/deepseek-web.md)（B 通道部署：wasmtime、`sha3_wasm_bg.wasm` 与 `userToken` 获取、模型预设表、B 主 A 辅统一模型名配置、会话机制、协议要点、限制、排错 FAQ、OrcaTerm AI 自然语言部署段）；`docs/adapter-guide.md` 增加能力声明与会话型适配器写法；`docs/architecture.md` 第 8 节；README 定位改写。

### 变更
- `GatewayConfig.balance_strategy` 默认 `balanced`（原先只有权重轮询，等价于 `strategy="priority"`；需要旧行为时显式配置）。
- `Channel` ORM 增加 `model_mapping`；版本号统一 `0.4.0`。

### 测试
- 测试数 56 → 70：新增 `tests/test_v04.py`（14 个）：能力清单与详情接口、model_mapping 改写/别名模型列表/日志记原名、带 tools 跳过不支持 function call 的渠道并回落到支持渠道、balanced 严格交替与 inflight 惩罚、priority 权重回归、ConversationStore 复用/篡改/换话题判定、flatten 处理 content 数组、deepseek-web 流式 reasoning/content/usage/parent 传递/会话复用/开关切换/pow 头内容/换话题新会话、401 报错、test() 探活、process_update 快照与 BATCH tokens、注册能力。
- 真实 wasm 求解器单独验证：`DeepSeekPowSolver` 对样例挑战输出 `answer=86022`（wasm 来自社区参考仓库，未入仓）。

### 已知限制
- `deepseek-web` 端到端真实账号调用**未验证**（协议按 2026-09 社区验证的公开行为规格 + MockTransport 单测；PoW 求解器已用真实 wasm 验证）；`x-client-version` 等头随站点变化，可配 `client_version`/`client_headers`。
- 网页版不支持 function calling（能力声明 false，带 tools 自动走官方渠道）；未做文件/图片上传（`ref_file_ids` 空）。
- 会话记录与在途计数均在单进程内存；多 worker 各自独立。

## v0.3.0 — 2026-12-30

面向「主要用途：反代 DeepSeek 官方 API」的一次能力补齐（含 Claude Code 这类带 `tools` 的 Anthropic 客户端直连）。

### 新增
- **`deepseek` 专用适配器**（`revgate_adapters/deepseek.py`，继承 `openai-compat`）：
  - 默认 `base_url=https://api.deepseek.com/v1`（只填 `https://api.deepseek.com` 自动补 `/v1`），默认模型 `["deepseek-flash", "deepseek-v4-pro"]`，渠道只填 `api_key` 即可用；
  - 渠道级默认 `thinking: {"type": "enabled"}`、`reasoning_effort: "high"`（渠道 config 未写时生效，写了以渠道为准；请求显式带 `thinking`/`reasoning_effort` 时以请求为准；渠道写 `thinking: null` 可关闭默认注入）；
  - 复用 `OpenAICompatAdapter` 的 SSE/整包 JSON 解析，流式与非流式 `tool_calls`、`reasoning_content` 均能解析。
- **`Delta.tool_calls` 与 `merge_tool_call_fragments`**（`revgate-core`）：统一承载 OpenAI 流式 `delta.tool_calls` 片段；`OpenAICompatAdapter` 流式/非流式都会产出 `tool_calls`；解析 `finish_reason`。
- **OpenAI `/v1/chat/completions` 工具透传**：流式 `delta.tool_calls` 原样下发并在末尾聚合校验；非流式拼出 `message.tool_calls`（无正文时 `content=null`，`finish_reason=tool_calls`）；**带 `tools`/`functions` 的请求跳过响应缓存**（工具结果依赖外部执行，缓存语义不成立）。
- **Anthropic `/v1/messages` 工具调用与思考块**：
  - 请求翻译：`tools` → OpenAI `function` 工具（跳过无 `input_schema` 的服务端内置工具）；`tool_choice`（`auto`/`any→required`/`tool→指定函数`/`none`）；assistant `tool_use` 块 → `tool_calls`；user `tool_result` 块 → `role:"tool"` 消息（剩余 text 合并成紧随其后的 user 消息）；assistant `thinking` 块 → `reasoning_content`；带 `tool_use` 但缺 thinking 块时按 `gateway.inject_reasoning_content`（默认 `true`）补 `reasoning_content: ""`（DeepSeek 带 tools 强制要求回传，缺失 400）；
  - `thinking` → DeepSeek `thinking: {"type":"enabled"/"disabled"}`；`output_config.effort` → `reasoning_effort`（`medium` 归一到 `high`）；
  - 响应翻译（非流式）：`reasoning_content` → `thinking` 块（带确定性合成 `signature`），`tool_calls` → `tool_use` 块（`input` 解析自 JSON 字符串，非法 JSON 兜底为 `{"__raw_arguments__": ...}`），无正文不输出空 text 块；`stop_reason` 映射 `tool_calls→tool_use`；
  - 响应翻译（流式）：`_AnthropicStreamState` 状态机按到达顺序切块 —— `thinking`（`thinking_delta` + 收尾 `signature_delta`）→ `text`（`text_delta`）→ `tool_use`（`input_json_delta`，多工具依次成块），`content_block_stop` 顺序收尾，最后 `message_delta` + `message_stop`；带 tools 跳过缓存。
- **`web-session` 模板**：`_extract_delta` 增加 `tool_calls` 透传。
- **配置**：`gateway.inject_reasoning_content`（默认 `true`）；`config.example.yaml` 增加 `deepseek` 适配器预设。
- **文档**：新增 [docs/deepseek.md](docs/deepseek.md)（反代 DeepSeek 的部署配置、多 Key 渠道轮询、Claude Code 接入 `/v1/messages`、OrcaTerm AI 自然语言部署指令）。

### 变更
- `gateway.first_token_timeout` 等既有行为不变；版本号统一升至 `0.3.0`。
- `/v1/messages` 不再拒绝 `tools`（v0.2 的 400 占位逻辑移除，对应旧测试改为 v0.3 工具/思考块测试）。

### 测试
- 测试数 44 → 56：新增 `tests/test_v03.py`（13 个）覆盖：工具片段合并、Anthropic 请求翻译（tools/tool_choice/thinking/tool_use/tool_result/reasoning_content 补齐与开关）、OpenAI 工具非流式与流式透传、带 tools 跳过缓存但普通请求仍命中缓存、Anthropic 思考块 + 工具非流式、Anthropic 思考块 + 工具流式事件序列（块 index、thinking_delta、signature_delta、input_json_delta、stop_reason）、多轮 tool_result 回传后 `reasoning_content` 还原、纯文本回归、`deepseek` 适配器注册/默认值/`/v1` 自动补全/MockTransport 流式与整包 JSON。

### 已知限制
- 工具调用流式交错：同一时刻多个并行工具调用若上游交错下发片段，当前状态机按顺序成块（DeepSeek 实测顺序下发，不受影响）。
- Anthropic 请求里的 `image` 块仍以 `[image]` 占位（尚未做 OpenAI `image_url` 转换）；DeepSeek 本地/中转部署如需看图（`deepseek-flash` 支持图像）需后续版本补齐。
- 合成 `signature` 不经校验，客户端原样回传即可；未验证所有第三方 Anthropic 客户端对非空 signature 的兼容性（**未验证**）。
- 其余同 v0.2：Postgres、Docker 未在真实环境验证（**未验证**）；RPM/并发计数单进程内存态。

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