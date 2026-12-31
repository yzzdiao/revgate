#!/usr/bin/env bash
# 定时重试包装：等 revgate.example.com 的 DNS 生效后自动执行 enable-revgate-https.sh，成功后把本 cron 删掉。
# 安装（一次性）：
#   (crontab -l 2>/dev/null; echo '*/3 * * * * bash /opt/revgate/deploy/auto-https.sh >/dev/null 2>&1') | crontab -
# 说明：DNS 未生效时静默退出（不计入重试次数）；DNS 生效后最多尝试 6 次（避免触发 Let's Encrypt 失败验证限速）。
DOMAIN="${REVGATE_DOMAIN:-revgate.example.com}"
LOG=/var/log/revgate-https.log
ATT=/opt/revgate/.https-attempts

if ! getent hosts "$DOMAIN" >/dev/null 2>&1; then
  exit 0
fi

n=$(cat "$ATT" 2>/dev/null || echo 0)
if [ "$n" -ge 6 ]; then
  echo "$(date '+%F %T') 已尝试 6 次仍未成功，停止自动重试，请手动排查（日志见 $LOG）" >> "$LOG"
  crontab -l 2>/dev/null | grep -v 'auto-https.sh' | crontab -
  exit 1
fi
echo $((n + 1)) > "$ATT"

if bash "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/enable-revgate-https.sh" >> "$LOG" 2>&1; then
  crontab -l 2>/dev/null | grep -v 'auto-https.sh' | crontab -
  rm -f "$ATT"
  echo "$(date '+%F %T') HTTPS enabled -> https://$DOMAIN" >> "$LOG"
fi
