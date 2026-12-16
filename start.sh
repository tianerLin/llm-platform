#!/bin/bash
# GLM 大模型平台 · 常驻启动脚本（在 124.128 服务器上运行）
# 用法: bash start.sh [start|stop|restart|status]   默认 start
# 特性: 开机自启/崩溃自动拉起(--restart unless-stopped)；SQLite 挂载在 ./data，重建容器数据不丢
set -e
cd "$(dirname "$0")"
IMAGE="llm-platform:1.0"
NAME="llm-platform"
PORT=8000
DATA="$PWD/data"

case "${1:-start}" in
  stop)   docker rm -f "$NAME" >/dev/null 2>&1 || true; echo "已停止"; exit 0 ;;
  status) docker ps -a --filter "name=$NAME" --format '{{.Names}}  {{.Status}}  {{.Ports}}'; exit 0 ;;
esac

# start / restart：先清掉旧容器，保证配置生效
docker rm -f "$NAME" >/dev/null 2>&1 || true
if ! docker image inspect "$IMAGE" >/dev/null 2>&1; then
  if [ -f llm-platform.tar ]; then
    echo "本地无镜像，从 llm-platform.tar 加载..."
    docker load -i llm-platform.tar
  else
    echo "缺少镜像，也没有 llm-platform.tar，请先运行: bash build.sh"; exit 1
  fi
fi
mkdir -p "$DATA"
# LDAP 凭据等敏感配置从同目录 .env 读取(该文件不入 git)
ENV_ARGS=""
if [ -f "$PWD/.env" ]; then ENV_ARGS="--env-file $PWD/.env"; fi
docker run -d --name "$NAME" --restart unless-stopped \
  -p "$PORT":8000 \
  -v "$DATA":/data \
  $ENV_ARGS \
  "$IMAGE"
IP=$(hostname -I 2>/dev/null | awk '{print $1}')
echo "启动完成: http://${IP:-<服务器IP>}:$PORT  （数据目录: $DATA）"
docker ps --filter "name=$NAME" --format '{{.Names}}  {{.Status}}  {{.Ports}}'
