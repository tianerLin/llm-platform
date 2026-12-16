# GLM 大模型平台

公司内网轻量 LLM 网关：域账号登录、自助申请 API Key、OpenAI 兼容代理（多模型分组 + 负载均衡 + 故障切换）、按人按模型的 token 用量统计、节点监控与 node_exporter 一键远程部署。

## 技术形态

- 后端：FastAPI + SQLite（`app.py` 单文件）
- 前端：内嵌单页 HTML（`static/index.html`，中文界面）
- 部署：Docker 单容器，对外仅 8000 端口

## 功能

| 功能 | 说明 |
|---|---|
| 域账号登录 | 直连公司 AD（LDAP）验证；会话落库，24 小时滑动过期，重启不掉线 |
| API 令牌管理 | 每个模型一把 `sk-` Key，客户端填 Base URL + 模型名 + Key 即可调用 |
| 多模型分组 | 管理员页面添加模型（如 DeepSeek）及其后端池，即时生效，无需重启 |
| 负载均衡 | 按实时负载（排队/运行/KV 缓存）择优分发，故障自动切换 |
| 用量统计 | 流式/非流式均记账；用户画像（自己）、用量总览（全员，可导出 CSV） |
| 节点监控 | node_exporter 采集 CPU/内存，vLLM 指标（KV 缓存/排队），15 秒刷新 |
| 远程部署 | 添加节点时填 SSH 凭据，自动推送并安装 node_exporter（systemd 托管） |

## 部署

```bash
# 1) 配置 LDAP 凭据（不入库）
cat > .env <<'EOF'
LDAP_BIND_DN=你的AD服务账号
LDAP_BIND_PW=对应的密码
EOF

# 2) 构建镜像并启动（常驻，重启自拉起）
bash build.sh
bash start.sh          # start / stop / restart / status

# 3) 管理员（默认 ROOT_USERS=lys48341，可用环境变量覆盖）
```

数据目录 `./data/llmgate.db`（挂载在容器外，重建容器不丢）。

## 环境变量

| 变量 | 默认 | 说明 |
|---|---|---|
| `ROOT_USERS` | `lys48341` | 内置管理员账号（逗号分隔） |
| `LDAP_URL` | `ldap://10.153.0.61:3268` | AD 地址 |
| `LDAP_BIND_DN` / `LDAP_BIND_PW` | 空（必填） | AD 服务账号，走 `.env` 注入 |
| `BACKENDS` / `MODEL_ALIAS` | 两台 GLM 后端 / `glm-5.3-flash` | 首次启动种子模型组，之后以数据库为准 |
| `SESSION_TTL_HOURS` | `24` | 会话滑动过期时长 |
| `DB_PATH` / `CACHE_DIR` | 详见 Dockerfile | 数据库与 node_exporter 缓存路径 |
