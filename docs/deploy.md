# 服务器部署手册（Docker + Nginx HTTPS）

面向「一台腾讯云/阿里云 Linux 服务器、已有 Nginx 在 80/443、用 Cloudflare 管 DNS」的部署方式。仓库自带 `Dockerfile`、`docker-compose.yml`、`deploy/` 三件套，按本文从零到 `https://revgate.gatsbyzz.site` 可用。

## 0. 拓扑

```
客户端/浏览器
   │  https://revgate.gatsbyzz.site  (Cloudflare DNS only → 服务器 43.143.27.77)
   ▼
Nginx :443  (deploy/nginx-revgate-ssl.conf，SSE 关缓冲、600s 读超时)
   │  http://127.0.0.1:8787
   ▼
docker 容器 revgate（127.0.0.1:8787 → 容器 3000，非 root uid 10001，镜像内含 wasmtime）
   ├─ /opt/revgate/data/revgate.db        SQLite（渠道/令牌/日志/统计，挂卷持久化）
   ├─ /opt/revgate/data/sha3_wasm_bg.wasm DeepSeek 网页版 PoW 用（deepseek-web 渠道引用）
   └─ /opt/revgate/config.yaml            只读挂载（REVGATE_ADMIN_TOKEN 从 .env 注入）
```

## 1. 服务器目录布局

```
/opt/revgate/
├── Dockerfile / docker-compose.yml / packages/ / apps/ / deploy/ ...   # 仓库源码
├── .env                 # REVGATE_ADMIN_TOKEN=<强随机口令>（chmod 600）
├── config.yaml          # 运行配置（从 config.example.yaml 复制改）
├── CREDENTIALS.txt      # 交付凭据（管理台口令、API Key；chmod 600，可自行删除）
└── data/
    ├── revgate.db                 # 首次启动自动建表
    └── sha3_wasm_bg.wasm          # deepseek-web 渠道用，chmod 644
```

目录属主：`data/` 需要容器用户可写 → `chown -R 10001:10001 /opt/revgate/data`；`config.yaml` 644 即可（容器只读）。

## 2. 部署步骤

```bash
# ① 代码上传（本机打包排除大目录后 scp，或 git clone）
tar --exclude=.venv --exclude=.git --exclude=data --exclude=.pytest_cache --exclude='__pycache__' -czf /tmp/revgate.tgz .
scp revgate.tgz root@<服务器>:/opt/revgate-src.tgz
# 服务器上：mkdir -p /opt/revgate && tar -xzf /opt/revgate-src.tgz -C /opt/revgate

# ② .env（管理口令必须够强，compose 缺它直接报错）
cd /opt/revgate
printf 'REVGATE_ADMIN_TOKEN=%s\nREVGATE_BIND=127.0.0.1:8787\n' "$(openssl rand -hex 24)" > .env
chmod 600 .env

# ③ config.yaml（在 config.example.yaml 基础上改 server.cors_origins / adapters 默认值即可）
cp config.example.yaml config.yaml

# ④ data 目录 + wasm（见 docs/deepseek-web.md §1）
mkdir -p data && cp sha3_wasm_bg.wasm data/ && chown -R 10001:10001 data

# ⑤ 构建并启动
docker compose up -d --build
docker compose ps          # STATUS 应为 Up (healthy)，首次约 15s 后变 healthy
curl -s http://127.0.0.1:8787/healthz   # {"ok":true}
```

## 3. Nginx 反代 + HTTPS

### 3.1 先上 HTTP 反代（DNS 未生效前也能先配好）

```bash
cp /opt/revgate/deploy/nginx-revgate-http.conf /etc/nginx/sites-available/revgate
ln -sf /etc/nginx/sites-available/revgate /etc/nginx/sites-enabled/revgate
nginx -t && systemctl reload nginx
```

### 3.2 DNS（Cloudflare 控制台，无 API 凭据只能手动）

在 `gatsbyzz.site` 区域添加记录：类型 `A`，名称 `revgate`，内容 `43.143.27.77`，代理状态 **DNS only（灰云）**。等 `getent hosts revgate.gatsbyzz.site` 返回 IP。

### 3.3 签发证书并切 HTTPS（幂等，可定时重试）

```bash
bash /opt/revgate/deploy/enable-revgate-https.sh   # 退出码 2 = DNS 还没生效
```

脚本做四件事：`acme.sh --issue -w /var/www/acme --keylength ec-384`（HTTP-01；证书已存在则跳过签发）→ `--install-cert` 写到 `/etc/nginx/ssl/revgate.gatsbyzz.site_bundle.pem` + `.key` 并挂 reload → 把 `deploy/nginx-revgate-ssl.conf` 装到 `sites-available/revgate` → `nginx -t && systemctl reload nginx`。

DNS 还没加时，用 `deploy/auto-https.sh` 定时等：DNS 未生效时静默跳过；一旦解析生效自动执行 `enable-revgate-https.sh`（签发 → 装证书 → 切 HTTPS → reload），成功后自删这条 cron；DNS 生效后最多尝试 6 次（避免触发 Let's Encrypt 失败验证限速）并写日志 `/var/log/revgate-https.log`。

```bash
(crontab -l 2>/dev/null | grep -v auto-https.sh; echo '*/3 * * * * bash /opt/revgate/deploy/auto-https.sh >/dev/null 2>&1') | crontab -
tail -f /var/log/revgate-https.log   # 观察是否切到 HTTPS
```

### 3.4 部署后验收

```bash
docker compose ps                                                # Up (healthy)
docker compose exec revgate python -c "import wasmtime; print('wasmtime ok')"
curl -s https://revgate.gatsbyzz.site/healthz                    # {"ok":true}（证书未签前用 http）
curl -sN https://revgate.gatsbyzz.site/v1/chat/completions -H "Authorization: Bearer sk-rev-..." \
  -H "Content-Type: application/json" -d '{"model":"deepseek-chat","stream":true,"messages":[{"role":"user","content":"你好"}]}'
```

## 4. 初始配置（管理台）

1. 打开 `https://revgate.gatsbyzz.site/admin`，输入 `.env` 里的 `REVGATE_ADMIN_TOKEN`。
2. 「渠道」→ 新增 `deepseek-web` 渠道（B 主）：
   - 优先级 `1`，配置 JSON：`{"user_token":"<浏览器 localStorage.userToken 的 value>","pow_wasm":"/app/data/sha3_wasm_bg.wasm","models":["web-deepseek","web-deepseek-think","web-deepseek-search","web-deepseek-search-think","web-deepseek-pro"]}`
   - 模型映射：`{"deepseek-chat":"web-deepseek-think","deepseek-reasoner":"web-deepseek-pro"}`
   - 点「测试」应返回 ok（探活 `chat_session/create`）。
3. （可选，A 辅）新增 `deepseek` 官方渠道：优先级 `10`，配置 `{"api_key":"sk-..."}`，模型映射 `{"deepseek-chat":"deepseek-flash","deepseek-reasoner":"deepseek-v4-pro"}`。
4. 「令牌」→ 新增 API Key（`sk-rev-...`，明文只显示一次）。客户端统一用 `model=deepseek-chat` / `deepseek-reasoner`。

> 容器内 wasm 路径是 **`/app/data/sha3_wasm_bg.wasm`**（宿主机 `/opt/revgate/data/sha3_wasm_bg.wasm` 的挂载点），不是宿主机路径。
> 换过期 `user_token`：渠道列表点「编辑」→ 改 `user_token` → 保存即可（改 config 会自动复位健康状态）。

## 5. 升级

```bash
# 本机把新版本代码传上去后：
cd /opt/revgate && docker compose up -d --build   # 重新构建镜像并重建容器；data/ 挂卷不丢
docker compose logs --tail 50                     # 启动时自动 alembic upgrade head
```

只改 `config.yaml` / `.env` 后 `docker compose up -d`（或 `docker compose restart`）即可；只改适配器代码不想重建镜像时，也可把插件目录挂进容器后用管理台「重载适配器」。

## 6. 备份与恢复

```bash
# 备份（SQLite 在线备份用 .backup，不要直接 cp 正在写的文件）
mkdir -p /root/backups/revgate
docker exec revgate python - <<'PY'
import sqlite3; con = sqlite3.connect("/app/data/revgate.db"); con.execute("backup disk = ?", ("/app/data/revgate.bak",)); con.close()
PY
cp /opt/revgate/data/revgate.bak /root/backups/revgate/revgate-$(date +%F-%H%M).db
# 恢复：停容器 → 用备份覆盖 /opt/revgate/data/revgate.db → 改属主 10001:10001 → 起容器
```

## 7. 安全清单

- [ ] `REVGATE_ADMIN_TOKEN` 为 ≥32 字符随机串，只放 `.env`（600），不入库不入仓库
- [ ] 管理台只走 HTTPS；不对外暴露 8787（compose 只绑 `127.0.0.1`）
- [ ] 渠道 `config` 含 `user_token` / `api_key` 明文存库（SQLite 权限 600，仅容器/root 可读）；后续版本计划 AES 加密
- [ ] `config.yaml` 的 `server.cors_origins` 如只给自己脚本用可收紧为 `[]` 或具体域名
- [ ] 定期备份 `data/revgate.db`；`.env`、`CREDENTIALS.txt` 备份到安全位置

## 8. 排错

| 现象 | 原因 / 处理 |
|---|---|
| `docker compose up` 报 `REVGATE_ADMIN_TOKEN` 必填 | `.env` 不在 `/opt/revgate` 或没写该变量 |
| 容器重启循环，日志 `unable to open database file` | `data/` 属主不对：`chown -R 10001:10001 /opt/revgate/data` |
| 管理台能开但 502 | 容器没起或宿主端口不是 8787：核对 `.env` 的 `REVGATE_BIND` 与 Nginx `proxy_pass` |
| SSE 流式被攒成一坨才返回 | Nginx 缺 `proxy_buffering off` / `X-Accel-Buffering no`，用 `deploy/nginx-revgate-ssl.conf` 覆盖 |
| `enable-revgate-https.sh` 退出码 2 | DNS 未生效：Cloudflare 加 `revgate A 43.143.27.77`（灰云）后再跑 |
| 管理台 401 | 口令是 `.env` 里的 `REVGATE_ADMIN_TOKEN`（不是 config.yaml 里的占位值，环境变量优先） |