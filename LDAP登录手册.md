# GLM 平台 · LDAP 登录手册

> 适用版本：2026-12（单文件 app.py 架构）
> 阅读对象：平台管理员 / 运维

---

## 1. 登录链路总览

```
用户浏览器 ──POST /api/login──► GLM 平台(FastAPI)
                                  │
                                  ├─① 服务账号绑定 → AD 检索用户 DN
                                  ├─② 用户 DN + 用户密码再绑定（真实验密）
                                  └─③ 通过 → 写 sessions 表，发 24h 滑动会话
```

平台**不存储任何用户密码**，每次登录都直连公司 AD 现场验证。

## 2. 配置项

| 环境变量 | 默认值 | 说明 |
|---|---|---|
| `LDAP_URL` | `ldap://10.153.0.61:3268` | AD 域控地址。**3268 是全局编录（GC）端口**，检索全林；普通 LDAP 是 389，LDAPS 是 636 |
| `LDAP_BIND_DN` | 空（必填） | 服务账号（用于检索用户），如 `xxx@h3c.huawei-3com.com` |
| `LDAP_BIND_PW` | 空（必填） | 服务账号密码 |
| `LDAP_BASE` | `dc=h3c,dc=huawei-3com,dc=com` | 检索起点（一般不用动） |
| `ROOT_USERS` | `lys48341` | 内置管理员，逗号分隔；恒为 root，页面无法降权 |
| `SESSION_TTL_HOURS` | `24` | 会话滑动过期时长（每次使用自动续期） |

**凭据存放位置**（`.env` 文件，已被 .gitignore 排除，绝不入库）：

| 位置 | 路径 | 加载方式 |
|---|---|---|
| 124.128 服务器 | `/opt/llm-platform/.env`（权限 600） | `start.sh` 自动 `--env-file` 注入容器 |
| 本机开发 | `llm-platform\.env` | 启动前 `export $(grep -v '^#' .env \| xargs)` |

`.env` 模板：

```ini
LDAP_BIND_DN=<服务账号UPN>
LDAP_BIND_PW=<服务账号密码>
# LDAP_URL=ldap://10.153.0.61:3268   # 可选，覆盖默认
```

## 3. 认证流程细节（两阶段绑定）

1. **服务账号绑定**：平台用 `LDAP_BIND_DN/PW` 连上 AD，在 `LDAP_BASE` 下按 `sAMAccountName=<用户名>` 检索，取到用户的 DN、显示名、邮箱。查不到 → 登录失败。
2. **用户身份验证**：用**第 1 步查到的用户 DN + 用户输入的密码**做第二次绑定。绑定成功即密码正确；任何异常（密码错、账号禁用/锁定）→ 返回 401「域账号或密码错误」。
3. **发会话**：验证通过后生成随机 token 写入 `sessions` 表（含 24h 过期时间），前端存 localStorage，之后每次 API 调用带 `Authorization: Bearer <token>`，活跃时自动续期 24h。

细节说明：

- 用户名做了 LDAP 过滤字符转义（`escape_filter_chars`），防 LDAP 注入
- 连接超时 5s、读超时 8s，AD 不可达时登录会在数秒内失败而非挂死
- 会话在登录时顺带清理过期记录；服务重启**不掉线**（会话在数据库）
- 角色规则：`ROOT_USERS` 内账号登录恒为管理员；其他用户的角色以数据库为准（管理员可在「用量总览」页用下拉框调整，重启/登录不回退）

## 4. 日常运维

### 4.1 验证 LDAP 链路（不依赖真实用户密码）

服务器上执行：

```bash
ssh sysci@192.168.124.128
docker exec llm-platform python -c "
import os, sys
from ldap3 import Server, Connection
url = os.environ.get('LDAP_URL', 'ldap://10.153.0.61:3268')
srv = Server(url, get_info=None, connect_timeout=5)
c = Connection(srv, user=os.environ['LDAP_BIND_DN'], password=os.environ['LDAP_BIND_PW'],
               auto_bind=True, receive_timeout=8)
c.search('dc=h3c,dc=huawei-3com,dc=com', '(sAMAccountName=lys48341)', 'SUBTREE',
         attributes=['displayName'])
print('OK:', c.entries[0].entry_dn if c.entries else '账号未找到')
"
```

- 输出 DN → 链路和服务账号都正常
- 报 `LDAPSocketOpenError` → 网络不通（见 5）
- 报 `invalid credentials` → 服务账号密码失效（见 4.2）

### 4.2 更换服务账号 / 修改密码

```bash
# 1) 编辑服务器 .env（只改这两行）
vim /opt/llm-platform/.env
# LDAP_BIND_DN=新账号
# LDAP_BIND_PW=新密码

# 2) 重启容器使 .env 重新加载
cd /opt/llm-platform && bash start.sh

# 3) 用 4.1 的命令验证
```

本机开发实例同理：改本地 `.env` → 重启 python 进程。

### 4.3 提升某人为管理员

推荐：管理员登录平台 → 「用量总览」→ 角色下拉框改为管理员 → 对方**下次登录**生效（左侧出现用量总览/节点监控/模型管理页签）。
兜底：把账号加入容器环境变量 `ROOT_USERS`（逗号分隔）后 `bash start.sh`。

## 5. 故障排查

| 现象 | 可能原因 | 处理 |
|---|---|---|
| 登录报「域账号或密码错误」 | ① 密码真的错了 ② AD 侧账号锁定/禁用 ③ **服务账号密码失效**（平台连不上 AD 也是这个报错） | 先跑 4.1 区分：脚本通 → 用户侧问题；脚本不通 → 平台/AD 侧问题 |
| 4.1 报 `LDAPSocketOpenError` | 域控不可达：网络策略变更、AD 故障 | `telnet 10.153.0.61 3268` 测连通；找域管确认 GC 端口 |
| 4.1 报 invalid credentials | 服务账号密码过期/被改 | 按 4.2 更新 `.env` |
| 服务账号能通但某用户登录失败 | 用户不在检索范围内、sAMAccountName 不一致 | 用 4.1 脚本把 `lys48341` 换成该用户名试检索 |
| 登录成功但一会就掉线 | 正常设计外的提前过期 | 确认服务器系统时间正常（过期按 localtime 比较）；`SESSION_TTL_HOURS` 是否被改小 |
| 改了 .env 不生效 | 容器未重建 | `bash start.sh`（脚本会删旧容器重建并加载 .env） |

## 6. 安全要点

- `.env` 权限保持 600，**永远不进 git**（.gitignore 已排除，新增文件注意别把密码写进代码/文档）
- 服务账号遵循最小权限：只需「登录 + 读目录」权限即可，不要用域管账号
- 平台数据库里只有：用户名、显示名、邮箱、角色、会话 token——**没有密码**，泄露数据库不等于泄露域密码
- 服务账号密码按公司策略定期轮换（4.2 流程 1 分钟）
- 如公司启用 LDAPS，把 `LDAP_URL` 改为 `ldap://…:636`→`ldaps://…:636` 即可（ldap3 自动走 TLS）
