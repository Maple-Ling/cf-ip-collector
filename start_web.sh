#!/bin/bash
# 启动 Web 状态页面（后台常驻，端口 33336）
# 用法: ./start_web.sh          启动
#       ./start_web.sh stop     停止

cd "$(dirname "$0")" || exit 1
PORT=33336
PY=/usr/bin/python3
export PYTHONDONTWRITEBYTECODE=1

if [ "$1" = "stop" ]; then
    pkill -f "web.py --port $PORT" 2>/dev/null && echo "已停止" || echo "未在运行"
    exit 0
fi

if pgrep -f "web.py --port $PORT" >/dev/null 2>&1; then
    echo "已在运行: http://$(hostname -I 2>/dev/null | awk '{print $1}'):$PORT/"
    exit 0
fi

nohup "$PY" web.py --port "$PORT" > logs/web.log 2>&1 &
sleep 1
if pgrep -f "web.py --port $PORT" >/dev/null 2>&1; then
    IP=$(hostname -I 2>/dev/null | awk '{print $1}')
    echo "已启动: http://${IP:-127.0.0.1}:$PORT/"
else
    echo "启动失败，查看 logs/web.log"
fi
