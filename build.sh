#!/bin/bash
# GLM 大模型平台 · 构建镜像并导出离线 tar 包（在 124.128 服务器上运行）
set -e
cd "$(dirname "$0")"
IMAGE="llm-platform:1.0"
docker build -t "$IMAGE" .
docker save -o llm-platform.tar "$IMAGE"
echo "构建完成，离线包: llm-platform.tar ($(du -h llm-platform.tar | cut -f1))"
