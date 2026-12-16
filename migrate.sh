#!/bin/bash
# GLM 大模型平台 · 一键迁移到 124.128 服务器
# 用法: bash migrate.sh 用户名@192.168.124.128     （把「用户名」换成你登录服务器用的账号）
# 动作: 打包上传 -> 服务器上构建镜像并导出 llm-platform.tar -> 常驻启动容器
set -e
SERVER="${1:?用法: bash migrate.sh 用户名@192.168.124.128}"
cd "$(dirname "$0")"
echo "==> 上传到 $SERVER:/opt/llm-platform 并构建启动（只需输入一次服务器密码）..."
tar czf - app.py static Dockerfile build.sh start.sh \
  | ssh "$SERVER" "mkdir -p /opt/llm-platform && tar xzf - -C /opt/llm-platform && cd /opt/llm-platform && bash build.sh && bash start.sh"
echo ""
echo "==> 迁移完成，浏览器访问: http://192.168.124.128:8000"
