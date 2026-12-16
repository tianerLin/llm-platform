# 域账号登录 LDAP 开发手册（协议级）

> 场景：你自己的系统**直连公司 AD** 验证域账号密码（不经过 GLM 平台）。
> 文档中的代码已在公司环境实测通过（Python 3.10+ / ldap3 2.9）。

---

## 1. 连接参数（必备四件套）

| 参数 | 值 | 说明 |
|---|---|---|
| LDAP 服务器 | `ldap://10.153.0.61:3268` | **3268 是全局编录（GC）端口**，可检索全林用户；389=普通 LDAP，636=LDAPS（加密） |
| Base DN | `dc=h3c,dc=huawei-3com,dc=com` | 检索起点（从根搜，覆盖所有 OU） |
| Bind DN | `<服务账号 UPN>`，如 `xxx@h3c.huawei-3com.com` | 只读服务账号，用于检索用户信息 |
| Bind Password | `<服务账号密码>` | 与上配套 |
| 用户标识字段 | `sAMAccountName` | 公司域账号登录名就存在这个字段（如 x30770） |

这四件套就是你在 new-api 等系统 LDAP 设置页里要填的全部内容（对应关系：LDAP 地址+端口 / Base DN / 管理 DN / 管理密码 / 用户字段）。

## 2. 验证原理：两阶段绑定

AD 不提供"传账号密码问对错"的接口，标准做法是**用身份去绑定（bind）**：

```
阶段1  服务账号绑定 ──► 按 sAMAccountName 检索用户，拿到用户 DN、显示名、邮箱、账号状态
阶段2  用户 DN + 用户输入的密码 再绑定一次 ──► 绑定成功 = 密码正确
```

好处：你的系统全程不碰密码存储，AD 是唯一事实源；密码错、账号禁用、AD 故障都能区分。

## 3. Python 完整实现（ldap3）

先装依赖：`pip install ldap3`

```python
from ldap3 import Server, Connection, SUBTREE
from ldap3.utils.conv import escape_filter_chars

LDAP_URL  = "ldap://10.153.0.61:3268"
LDAP_BASE = "dc=h3c,dc=huawei-3com,dc=com"
BIND_DN   = "<服务账号UPN>"
BIND_PW   = "<服务账号密码>"

def verify_domain_account(username: str, password: str) -> dict:
    """验证域账号。返回 {"ok": bool, "reason": str, "display": str, "email": str, "dn": str}
    reason 取值: user_not_found / account_disabled / bad_credentials / empty_password / ldap_unreachable"""
    if not username or not password:                      # 空密码必须拒绝，防匿名绑定假成功
        return {"ok": False, "reason": "empty_password"}
    try:
        srv = Server(LDAP_URL, get_info=None, connect_timeout=5)
        # ---- 阶段1: 服务账号绑定, 检索用户 ----
        with Connection(srv, user=BIND_DN, password=BIND_PW,
                        auto_bind=True, receive_timeout=8) as c:
            c.search(LDAP_BASE,
                     f"(sAMAccountName={escape_filter_chars(username)})",   # 防LDAP注入
                     SUBTREE, attributes=["displayName", "mail", "userAccountControl"])
            if not c.entries:
                return {"ok": False, "reason": "user_not_found"}
            e = c.entries[0]
            dn      = e.entry_dn
            display = str(e.displayName) if "displayName" in e else username
            email   = str(e.mail) if "mail" in e else ""
            uac     = int(e.userAccountControl[0]) if "userAccountControl" in e else 0
        if uac & 0x2:                                      # userAccountControl 的 ACCOUNTDISABLE 位
            return {"ok": False, "reason": "account_disabled"}
        # ---- 阶段2: 用户 DN + 密码二次绑定 = 真实验密 ----
        try:
            with Connection(srv, user=dn, password=password,
                            auto_bind=True, receive_timeout=8):
                pass
        except Exception:
            return {"ok": False, "reason": "bad_credentials"}
        return {"ok": True, "reason": "", "display": display, "email": email, "dn": dn}
    except Exception:
        return {"ok": False, "reason": "ldap_unreachable"}

# ---- 用法 ----
r = verify_domain_account("x30770", "用户输入的域密码")
if r["ok"]:
    print("登录成功:", r["display"], r["email"])
else:
    print("失败原因:", r["reason"])
```

成功时返回示例：

```json
{ "ok": true, "reason": "", "display": "徐凯林 (SWRD, CCSPL)",
  "email": "xxx@h3c.com", "dn": "CN=徐凯林,OU=partnerusers,DC=h3c,DC=huawei-3com,DC=com" }
```

## 4. 其他语言要点

**Java（unboundid-sdk 或 Spring Security LDAP）**：流程完全一致——`LDAPConnection(host, 3268)` → `bind(BIND_DN, BIND_PW)` → `search(BASE, SearchScope.SUB, "(sAMAccountName=...)")` 取 DN → `bind(用户DN, 密码)`，第二次 bind 抛 `LDAPException(resultCode=49)` 即密码错。

**Go（github.com/go-ldap/ldap/v3）**：`ldap.DialURL("ldap://10.153.0.61:3268")` → `conn.Bind(BIND_DN, BIND_PW)` → `ldap.NewSearchRequest(...)` 取 DN → `conn.Bind(dn, password)`，错误码 49 = 凭据错误。

## 5. 异常对照表

| 现象 | 阶段 | 原因 | 处理 |
|---|---|---|---|
| 连接超时 / socket 错误 | 建连 | 网络不通、端口不对、AD 故障 | `telnet 10.153.0.61 3268` 测连通 |
| invalid credentials | 阶段1 | **服务账号**的 DN/密码错 | 核对 BIND_DN/BIND_PW |
| 检索结果为空 | 阶段1 | 用户名不存在，或 Base DN 范围不含该 OU | 用正确的账号名试；必要时收窄/核对 Base DN |
| userAccountControl 含 0x2 | 阶段1 | 账号被禁用 | 拒绝登录，提示找管理员 |
| invalid credentials | 阶段2 | **用户**密码错（多次错会触发 AD 锁定，之后也报这个） | 正常返回"账号或密码错误" |
| 空/单字符密码意外"成功" | — | 匿名绑定假成功 | 代码里必须显式拒绝空密码（见第 3 节） |

## 6. 安全清单

- 服务账号只给「目录读取」权限，**不要用域管账号**
- 用户密码只在验密当次使用，**绝不落库、不打日志**
- 检索过滤值一律做转义（Python 用 `escape_filter_chars`），防 LDAP 注入
- 登录接口加限速（如同 IP 每分钟 N 次），防借你的系统暴力破解域密码
- 需要加密时把地址换成 `ldaps://10.153.0.61:636`（需确认域控已开 LDAPS）
- 服务账号密码按公司策略轮换，配到配置中心/环境变量，不要写死进代码仓库
