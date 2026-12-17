#!/bin/bash
# cf-ip-collector 每日任务
# 流程: 拉取 CM 优选池 -> 80/443 双端口独立测速 -> 推送 CF Worker KV -> 同步 DNS
# 由 crontab 每天 05:00 触发

cd "$(dirname "$0")" || exit 1
mkdir -p logs

# 调度层日志（与 collector 自己的 run.log 分开，避免重复写入）
LOG="logs/cron.log"
PY=/usr/bin/python3
export PYTHONDONTWRITEBYTECODE=1

# 日志超过 5MB 轮转
if [ -f "$LOG" ] && [ "$(stat -c%s "$LOG" 2>/dev/null || echo 0)" -gt 5242880 ]; then
    mv -f "$LOG" "$LOG.1"
fi

WORKER_URL=$("$PY" -c "import json;print(json.load(open('config.json')).get('worker_url','').rstrip('/'))" 2>/dev/null)
UPDATE_KEY=$("$PY" -c "import json;print(json.load(open('config.json')).get('update_key',''))" 2>/dev/null)

{
    echo ""
    echo "========== $(date '+%Y-%m-%d %H:%M:%S') 开始 =========="

    "$PY" fetch_ips.py
    RC1=$?

    "$PY" collector.py
    RC2=$?

    RC3="-"
    if [ "$RC2" = "0" ] && [ -n "$WORKER_URL" ] && [ -n "$UPDATE_KEY" ]; then
        echo "[$(date '+%Y-%m-%d %H:%M:%S')] [INFO] 同步 DNS ..."
        DNS_RESP=$(curl -sS -m 40 -X POST -H "X-Update-Key: $UPDATE_KEY" "$WORKER_URL/api/dns" 2>&1)
        RC3=$?
        echo "  DNS 响应: $DNS_RESP"
    else
        echo "[$(date '+%Y-%m-%d %H:%M:%S')] [WARN] 跳过 DNS 同步 (collector=$RC2)"
        RC3="skip"
    fi

    echo "---------- $(date '+%Y-%m-%d %H:%M:%S') 结束 (fetch=$RC1 collector=$RC2 dns=$RC3) ----------"
} >> "$LOG" 2>&1

exit 0
