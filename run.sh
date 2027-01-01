#!/bin/bash
cd "$(dirname "$0")" || exit 1
PY="${PYTHON:-python3}"
if [ ! -x "$PY" ]; then
  PY="$(command -v python3)"
fi
mkdir -p logs
if [ -f agent.pid ] && kill -0 "$(cat agent.pid)" 2>/dev/null; then
  echo "已在运行（PID $(cat agent.pid)）"
  exit 0
fi
nohup "$PY" agent.py >> logs/console.log 2>&1 &
echo $! > agent.pid
echo "微信助手已启动（PID $(cat agent.pid)）"
echo "日志：$(pwd)/logs/agent.log"
echo "停止：./stop.sh"