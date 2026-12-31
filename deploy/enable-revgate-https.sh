#!/usr/bin/env bash
# revgate.example.com 证书签发 + 443 站点启用（需先完成 DNS 解析：revgate A → <YOUR_SERVER_IP>，Cloudflare 灰云）
# 幂等：证书已存在时会直接复用并重新安装配置；DNS 未生效时以退出码 2 结束（可被定时重试）
# 用法：bash /opt/revgate/deploy/enable-revgate-https.sh
set -euo pipefail

DOMAIN="${REVGATE_DOMAIN:-revgate.example.com}"
ACME=/root/.acme.sh/acme.sh
DEPLOY_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
mkdir -p /var/www/acme /etc/nginx/ssl

if [ ! -x "$ACME" ]; then
  echo "未找到 acme.sh：$ACME" >&2
  exit 1
fi

echo "==> 检查 DNS 解析"
if ! getent hosts "$DOMAIN" >/dev/null 2>&1; then
  PUBLIC_IP="${REVGATE_PUBLIC_IP:-$(curl -s --max-time 3 https://api.ipify.org 2>/dev/null || echo "服务器公网 IP")}"
  echo "DNS 尚未解析：$DOMAIN 还没有 A/AAAA 记录。先在 Cloudflare 加一条 A 记录：revgate → ${PUBLIC_IP}（DNS only 灰云），生效后重试。" >&2
  exit 2
fi

echo "==> 签发证书（HTTP-01，webroot 走 80 端口 /.well-known/acme-challenge/）"
"$ACME" --issue -d "$DOMAIN" -w /var/www/acme --keylength ec-384 || true

echo "==> 安装证书并设置续期后 reload nginx"
"$ACME" --install-cert -d "$DOMAIN" --ecc \
  --fullchain-file "/etc/nginx/ssl/${DOMAIN}_bundle.pem" \
  --key-file "/etc/nginx/ssl/${DOMAIN}.key" \
  --reloadcmd "systemctl reload nginx"

echo "==> 切换 Nginx 到 HTTPS 正式配置"
if [ ! -f "$DEPLOY_DIR/nginx-revgate-ssl.conf" ]; then
  echo "缺少 $DEPLOY_DIR/nginx-revgate-ssl.conf" >&2
  exit 1
fi
cp "$DEPLOY_DIR/nginx-revgate-ssl.conf" /etc/nginx/sites-available/revgate
ln -sf /etc/nginx/sites-available/revgate /etc/nginx/sites-enabled/revgate
nginx -t
systemctl reload nginx
echo "OK -> https://$DOMAIN"
