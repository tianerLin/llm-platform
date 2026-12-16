# 域账号登录 API 用法

> 平台地址：生产 `http://192.168.124.128:8000`，本机 `http://127.0.0.1:8000`
> 所有请求/响应均为 JSON（`Content-Type: application/json`）
>
> **注意**：本文所有地址都是**平台服务地址**（你调 API 连的就是它）。真正的 LDAP/AD 域控是 `ldap://10.153.0.61:3268`，由平台后端去连接，API 调用方无需感知、也不要直连。

---

## 1. 登录：`POST /api/login`

**请求**

```json
{ "username": "x30770", "password": "对应的域密码" }
```

**成功 200**

```json
{
  "token": "9f3c1a...(48位随机十六进制)",
  "username": "x30770",
  "display": "徐凯林 (SWRD, CCSPL)",
  "role": "user"          // "root"=管理员
}
```

**失败 401**

```json
{ "detail": "域账号或密码错误" }
```

密码直接到公司 AD 现场验证，平台不存储密码。账号锁定/禁用、AD 不可达同样返回 401（约 5~8 秒内返回，不会挂死）。

**curl 示例**

```bash
curl -X POST http://192.168.124.128:8000/api/login \
  -H "Content-Type: application/json" \
  -d '{"username":"x30770","password":"你的域密码"}'
```

## 2. 携带会话令牌调用后续接口

登录拿到的 `token` 放在请求头里：

```
Authorization: Bearer <token>
```

会话规则：**24 小时滑动过期**（每次调用自动续期 24 小时），服务重启不掉线。任何接口返回 401 即会话已过期，应重新走登录。

### 2.1 查当前用户：`GET /api/me`

```bash
curl http://192.168.124.128:8000/api/me -H "Authorization: Bearer <token>"
```

```json
{
  "username": "x30770",
  "display_name": "徐凯林 (SWRD, CCSPL)",
  "role": "user",
  "created_at": "2026-12-14 10:00:00",
  "last_login": "2026-12-16 09:00:00"
}
```

### 2.2 退出登录：`POST /api/logout`

```bash
curl -X POST http://192.168.124.128:8000/api/logout -H "Authorization: Bearer <token>"
```

```json
{ "ok": true }
```

服务端会话立即销毁，之后该 token 再调用任何接口返回 401。

## 3. 错误码约定

| 状态码 | 含义 | 客户端应做的事 |
|---|---|---|
| 200 | 成功 | — |
| 401 | 未登录 / 会话过期 / 密码错误（登录接口） | 清除本地 token，重新登录 |
| 403 | 已登录但无权限（该接口仅管理员） | 提示无权限 |
| 400 | 参数不合法 | 检查请求体 |

## 4. 完整调用示例（Python）

```python
import requests

BASE = "http://192.168.124.128:8000"

# 1) 登录
r = requests.post(f"{BASE}/api/login",
                  json={"username": "x30770", "password": "域密码"})
r.raise_for_status()
token = r.json()["token"]
H = {"Authorization": f"Bearer {token}"}

# 2) 携带令牌访问
me = requests.get(f"{BASE}/api/me", headers=H).json()
print(me["display_name"], me["role"])

# 3) 任意接口遇 401 → 重新登录
if requests.get(f"{BASE}/api/me", headers=H).status_code == 401:
    token = requests.post(f"{BASE}/api/login",
                          json={"username": "x30770", "password": "域密码"}).json()["token"]

# 4) 退出（销毁服务端会话）
requests.post(f"{BASE}/api/logout", headers=H)
```

**JavaScript（fetch）登录示例**

```javascript
const r = await fetch('http://192.168.124.128:8000/api/login', {
  method: 'POST',
  headers: {'Content-Type': 'application/json'},
  body: JSON.stringify({username: 'x30770', password: '域密码'})
});
const {token, display, role} = await r.json();
localStorage.setItem('tk', token);   // 之后所有请求带 Authorization: Bearer <token>
```

## 5. 第三方系统复用本登录（可选）

如果你的系统想拿平台当统一域账号认证：

1. 用户在你的系统输入域账号密码 → 你的后端转发调 `POST /api/login`
2. 拿到 200/`token` 即认证通过（401 即拒绝），`role` 字段可顺便做权限分流
3. 你可以选择：自己维护用户态，或后续用 `GET /api/me` 校验 token 有效性
4. **不要**在你的系统里缓存/落库域密码，失败重试交给用户

## 6. 附：令牌可用的平台接口一览（均需 Bearer token）

| 接口 | 方法 | 权限 | 用途 |
|---|---|---|---|
| `/api/me` | GET | 登录即可 | 当前用户信息 |
| `/api/logout` | POST | 登录即可 | 销毁会话 |
| `/api/keys` | GET/POST | 登录即可 | 查/申请 API 令牌（每模型一把） |
| `/api/keys/{id}` | DELETE | 登录即可 | 吊销令牌 |
| `/api/models` | GET | 登录即可 | 可用模型列表 |
| `/api/my-usage` | GET | 登录即可 | 自己的用量画像 |
| `/api/stats`、`/api/stats/export` | GET | 管理员 | 全员用量/导出 CSV |
| `/api/nodes*`、`/api/models-config*`、`/api/users/{u}/role` | — | 管理员 | 监控/模型/角色管理 |

（`/v1/chat/completions`、`/v1/models` 不走本会话，用 `sk-` 开头的 API 令牌）
