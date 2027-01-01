#!/bin/bash
cd "$(dirname "$0")" || exit 1
if [ -f agent.pid ] && kill -0 "$(cat agent.pid)" 2>/dev/null; then
  kill "$(cat agent.pid)"
  sleep 1
  if kill -0 "$(cat agent.pid)" 2>/dev/null; then
    kill -9 "$(cat agent.pid)"
  fi
  rm -f agent.pid
  echo "已停止"
else
  echo "没有在运行"
  rm -f agent.pid
fi