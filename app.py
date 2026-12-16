import os, re, json, time, sqlite3, hashlib, secrets, threading
import asyncio, csv, io
from contextlib import asynccontextmanager
from datetime import datetime, timezone

import httpx
from fastapi import FastAPI, Request, HTTPException, Depends
from fastapi.responses import StreamingResponse, JSONResponse, FileResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

# ---------------- 配置 ----------------
# LDAP 凭据走环境变量注入(生产放 start.sh 同目录 .env 文件, 已 gitignore), 不随源码入库
LDAP_URL   = os.getenv("LDAP_URL",   "ldap://10.153.0.61:3268")
LDAP_BIND_DN = os.getenv("LDAP_BIND_DN", "")
LDAP_BIND_PW = os.getenv("LDAP_BIND_PW", "")
LDAP_BASE  = os.getenv("LDAP_BASE",  "dc=h3c,dc=huawei-3com,dc=com")
ROOT_USERS = [u.strip() for u in os.getenv("ROOT_USERS", "lys48341").split(",") if u.strip()]
MODEL_ALIAS = os.getenv("MODEL_ALIAS", "glm-5.3-flash")
BACKENDS   = [b.strip() for b in os.getenv("BACKENDS", "http://192.168.30.37:8979,http://10.99.12.159:8979").split(",") if b.strip()]
NODES      = []  # (name, ip)
for pair in os.getenv("NODES", "GPU节点A-192.168.30.37,GPU节点B-10.99.12.159").split(","):
    if pair.strip():
        name, ip = pair.strip().rsplit("-", 1)
        NODES.append((name, ip))
DB_PATH    = os.getenv("DB_PATH", os.path.join(os.path.dirname(os.path.abspath(__file__)), "llmgate.db"))
PORT       = int(os.getenv("PORT", "8000"))

# ---------------- 数据库 ----------------
db_lock = threading.Lock()
def db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn

def init_db():
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    c = db()
    c.executescript("""
    CREATE TABLE IF NOT EXISTS users(
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      username TEXT UNIQUE NOT NULL,
      display_name TEXT DEFAULT '',
      email TEXT DEFAULT '',
      role TEXT DEFAULT 'user',
      created_at TEXT DEFAULT (datetime('now','localtime')),
      last_login TEXT DEFAULT ''
    );
    CREATE TABLE IF NOT EXISTS keys(
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      user_id INTEGER NOT NULL,
      name TEXT DEFAULT '',
      key TEXT UNIQUE NOT NULL,
      created_at TEXT DEFAULT (datetime('now','localtime')),
      revoked INTEGER DEFAULT 0
    );
    CREATE TABLE IF NOT EXISTS usage_log(
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      user_id INTEGER NOT NULL,
      key_id INTEGER,
      model TEXT, backend TEXT,
      prompt_tokens INTEGER DEFAULT 0,
      completion_tokens INTEGER DEFAULT 0,
      created_at TEXT DEFAULT (datetime('now','localtime'))
    );
    CREATE TABLE IF NOT EXISTS nodes(
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      name TEXT NOT NULL,
      ip TEXT NOT NULL UNIQUE
    );
    CREATE TABLE IF NOT EXISTS sessions(
      token TEXT PRIMARY KEY,
      username TEXT NOT NULL,
      created_at TEXT DEFAULT (datetime('now','localtime')),
      expires_at TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS model_groups(
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      name TEXT NOT NULL,
      alias TEXT NOT NULL UNIQUE,
      backends TEXT NOT NULL,
      created_at TEXT DEFAULT (datetime('now','localtime'))
    );
    """)
    # 首次启动用环境变量种子 GLM 模型组与节点；之后以数据库为准（可在页面增删改）
    if c.execute("SELECT COUNT(*) FROM model_groups").fetchone()[0] == 0:
        c.execute("INSERT INTO model_groups(name, alias, backends) VALUES(?,?,?)",
                  ("GLM-5.3-Flash", MODEL_ALIAS, json.dumps(BACKENDS)))
    if c.execute("SELECT COUNT(*) FROM nodes").fetchone()[0] == 0:
        for name, ip in NODES:
            c.execute("INSERT OR IGNORE INTO nodes(name, ip) VALUES(?,?)", (name, ip))
    # 迁移: 老库的 keys 表补 group_id 并归入 GLM 组
    cols = [r[1] for r in c.execute("PRAGMA table_info(keys)").fetchall()]
    if "group_id" not in cols:
        c.execute("ALTER TABLE keys ADD COLUMN group_id INTEGER")
        gid = c.execute("SELECT id FROM model_groups ORDER BY id LIMIT 1").fetchone()
        if gid:
            c.execute("UPDATE keys SET group_id=? WHERE group_id IS NULL", (gid[0],))
    c.commit(); c.close()

def list_nodes():
    with db_lock, db() as c:
        return [(r["id"], r["name"], r["ip"])
                for r in c.execute("SELECT id, name, ip FROM nodes ORDER BY id").fetchall()]

# 模型分组(内存缓存, CRUD 后刷新): id -> {name, alias, backends}
GROUPS = {}
def reload_groups():
    with db_lock, db() as c:
        rows = c.execute("SELECT id, name, alias, backends FROM model_groups ORDER BY id").fetchall()
    GROUPS.clear()
    for r in rows:
        try: bes = [b.strip() for b in json.loads(r["backends"]) if b.strip()]
        except Exception: bes = []
        GROUPS[r["id"]] = {"id": r["id"], "name": r["name"], "alias": r["alias"], "backends": bes}

# ---------------- LDAP ----------------
def ldap_auth(username: str, password: str):
    """验证域账号。成功返回 {dn, display, email}，失败返回 None。"""
    try:
        from ldap3 import Server, Connection, SUBTREE
        from ldap3.utils.conv import escape_filter_chars
        srv = Server(LDAP_URL, get_info=None, connect_timeout=5)
        # 服务账号检索用户 DN
        with Connection(srv, user=LDAP_BIND_DN, password=LDAP_BIND_PW, auto_bind=True, receive_timeout=8) as c:
            c.search(LDAP_BASE, f"(sAMAccountName={escape_filter_chars(username)})", SUBTREE,
                     attributes=["displayName", "mail"])
            if not c.entries:
                return None
            e = c.entries[0]
            dn = e.entry_dn
            display = str(e.displayName) if 'displayName' in e else username
            email = str(e.mail) if 'mail' in e else ''
        # 用户 DN + 密码绑定验证
        with Connection(srv, user=dn, password=password, auto_bind=True, receive_timeout=8):
            pass
        return {"dn": dn, "display": display, "email": email}
    except Exception:
        return None

# ---------------- 会话（SQLite 持久化, 24 小时滑动过期, 服务重启不掉线） ----------------
SESSION_TTL_HOURS = int(os.getenv("SESSION_TTL_HOURS", "24"))

def new_session(username):
    t = secrets.token_hex(24)
    with db_lock, db() as c:
        c.execute("DELETE FROM sessions WHERE expires_at < datetime('now','localtime')")
        c.execute("""INSERT INTO sessions(token, username, expires_at)
                     VALUES(?,?,datetime('now','localtime','+24 hours'))""", (t, username))
        c.commit()
    return t

def current_user(request: Request):
    auth = request.headers.get("Authorization", "")
    token = auth[7:] if auth.startswith("Bearer ") else ""
    with db_lock, db() as c:
        row = c.execute("""SELECT username FROM sessions
                           WHERE token=? AND expires_at > datetime('now','localtime')""",
                        (token,)).fetchone()
        u = None
        if row:
            # 滑动续期: 活跃会话每次调用刷新 24 小时
            c.execute("""UPDATE sessions SET expires_at=datetime('now','localtime','+24 hours')
                         WHERE token=?""", (token,))
            c.commit()
            u = c.execute("SELECT * FROM users WHERE username=?", (row["username"],)).fetchone()
    if not u:
        raise HTTPException(401, "未登录或会话过期")
    return dict(u)

def require_root(u):
    if u["role"] != "root":
        raise HTTPException(403, "需要管理员权限")

# ---------------- 节点监控（后台采样线程）----------------
SAMPLES = {}  # (name) -> {"t": ts, "cpu": {core: idle_seconds}, "raw": {...}}
NODE_STATUS = {}
def parse_node_metrics(text):
    cpu_idle, mem_total, mem_avail, load1 = {}, None, None, None
    gpu_temp, gpu_fb, gpu_cnt = [], [], 0
    for line in text.splitlines():
        if line.startswith("node_cpu_seconds_total{") and 'mode="idle"' in line:
            m = re.search(r'cpu="([^"]+)".*? ([\d.]+)$', line)
            if m: cpu_idle[m.group(1)] = float(m.group(2))
        elif line.startswith("node_load1 "):
            load1 = float(line.split()[1])
        elif line.startswith("node_memory_MemTotal_bytes "):
            mem_total = int(float(line.split()[1]))
        elif line.startswith("node_memory_MemAvailable_bytes "):
            mem_avail = int(float(line.split()[1]))
        elif line.startswith("DCGM_FI_DEV_GPU_TEMP "):
            try: gpu_temp.append(float(line.split()[1]))
            except: pass
        elif line.startswith("DCGM_FI_DEV_FB_USED_BYTES{") or line.startswith("DCGM_FI_DEV_FB_USED "):
            try: gpu_fb.append(float(line.split()[1]))
            except: pass
    return cpu_idle, mem_total, mem_avail, load1, gpu_temp, gpu_fb

def parse_vllm_metrics(text):
    kv, running, waiting, gpu_limit = None, None, None, None
    for line in text.splitlines():
        if line.startswith("vllm:kv_cache_usage_perc{"):
            kv = float(line.rsplit(" ", 1)[1])
        elif line.startswith("vllm:num_requests_running{"):
            running = float(line.rsplit(" ", 1)[1])
        elif line.startswith("vllm:num_requests_waiting{"):
            waiting = float(line.rsplit(" ", 1)[1])
        elif line.startswith("vllm:cache_config_info{") and 'gpu_memory_utilization="' in line:
            m = re.search(r'gpu_memory_utilization="([\d.]+)"', line)
            if m: gpu_limit = float(m.group(1))
    return kv, running, waiting, gpu_limit

def vllm_base_for(ip: str):
    for b in BACKENDS:
        if b.startswith(f"http://{ip}:") or b == f"http://{ip}":
            return b
    return f"http://{ip}:8979"

def sampler():
    while True:
        for nid, name, ip in list_nodes():
            st = NODE_STATUS.setdefault(nid, {})
            st["name"], st["ip"] = name, ip
            # node_exporter: CPU / 内存 / 负载（+将来若部署 dcgm-exporter 则含 GPU 温度显存）
            try:
                r = httpx.get(f"http://{ip}:9100/metrics", timeout=5)
                cpu_idle, mt, ma, l1, gt, gf = parse_node_metrics(r.text)
                try:
                    r2 = httpx.get(f"http://{ip}:9400/metrics", timeout=5)
                    _, _, _, _, gt2, gf2 = parse_node_metrics(r2.text)
                    if gt2: gt, gf = gt2, gf2
                except Exception:
                    pass
                prev = SAMPLES.get(nid)
                usage = None
                if prev and cpu_idle and prev["cpu"]:
                    dt = time.time() - prev["t"]
                    busy_cores, n = 0.0, 0
                    for core, idle in cpu_idle.items():
                        p = prev["cpu"].get(core)
                        if p is not None and dt > 0:
                            busy_cores += max(0.0, 1 - (idle - p) / dt); n += 1
                    usage = round(100 * busy_cores / n, 1) if n else None
                st.update({
                    "ip": ip, "online": True, "cpu_pct": usage, "load1": l1,
                    "mem_total_gb": round(mt/2**30, 1) if mt else None,
                    "mem_used_pct": round(100*(1-ma/mt), 1) if mt and ma else None,
                    "gpu_temp_max": int(max(gt)) if gt else None,
                    "gpu_fb_gb": round(sum(gf)/2**30, 1) if gf else None,
                    "updated": datetime.now().strftime("%H:%M:%S"),
                })
                SAMPLES[nid] = {"t": time.time(), "cpu": cpu_idle}
            except Exception:
                st["online"] = False
            # vLLM 自带指标: KV 缓存占用 / 运行与排队请求 / 显存预留比例
            try:
                rv = httpx.get(vllm_base_for(ip) + "/metrics", timeout=5)
                kv, run, wait, glimit = parse_vllm_metrics(rv.text)
                st["vllm"] = {"online": True,
                              "kv_pct": round(kv*100, 1) if kv is not None else None,
                              "running": int(run) if run is not None else None,
                              "waiting": int(wait) if wait is not None else None,
                              "gpu_mem_limit_pct": int(round(glimit*100)) if glimit else None}
            except Exception:
                st["vllm"] = {"online": False}
        time.sleep(15)

@asynccontextmanager
async def lifespan(app):
    init_db()
    reload_groups()
    threading.Thread(target=sampler, daemon=True).start()
    yield

app = FastAPI(lifespan=lifespan)

# ---------------- 认证接口 ----------------
class LoginReq(BaseModel):
    username: str
    password: str

@app.post("/api/login")
def login(req: LoginReq):
    info = ldap_auth(req.username, req.password)
    if not info:
        raise HTTPException(401, "域账号或密码错误")
    with db_lock, db() as c:
        prev = c.execute("SELECT role FROM users WHERE username=?", (req.username,)).fetchone()
        # ROOT_USERS 内置管理员恒为 root; 其他用户保留库中角色(支持页面手动提升, 登录不回退)
        role = "root" if req.username in ROOT_USERS else (prev["role"] if prev else "user")
        c.execute("""INSERT INTO users(username, display_name, email, role, last_login)
                     VALUES(?,?,?,?,datetime('now','localtime'))
                     ON CONFLICT(username) DO UPDATE SET last_login=datetime('now','localtime'),
                       display_name=excluded.display_name, email=excluded.email, role=excluded.role""",
                  (req.username, info["display"], info["email"], role))
        u = c.execute("SELECT * FROM users WHERE username=?", (req.username,)).fetchone()
        c.commit()
    return {"token": new_session(req.username), "username": req.username,
            "display": info["display"], "role": role}

@app.get("/api/me")
def me(u=Depends(current_user)):
    return {k: u[k] for k in ("username", "display_name", "role", "created_at", "last_login")}

@app.post("/api/logout")
def logout(request: Request):
    auth = request.headers.get("Authorization", "")
    token = auth[7:] if auth.startswith("Bearer ") else ""
    with db_lock, db() as c:
        c.execute("DELETE FROM sessions WHERE token=?", (token,)); c.commit()
    return {"ok": True}

# ---------------- API Key 管理 ----------------
class KeyReq(BaseModel):
    name: str = "默认令牌"
    group_id: int = 0

@app.post("/api/keys")
def create_key(req: KeyReq, u=Depends(current_user)):
    g = GROUPS.get(req.group_id)
    if not g:
        raise HTTPException(400, "模型不存在")
    with db_lock, db() as c:
        if c.execute("SELECT COUNT(*) FROM keys WHERE user_id=? AND group_id=? AND revoked=0",
                     (u["id"], req.group_id)).fetchone()[0] > 0:
            raise HTTPException(400, f"每个模型仅可持有一个有效令牌（{g['name']} 已有），请先吊销")
        key = "sk-" + secrets.token_hex(20)
        c.execute("INSERT INTO keys(user_id, group_id, name, key) VALUES(?,?,?,?)",
                  (u["id"], req.group_id, req.name, key))
        c.commit()
    return {"key": key, "name": req.name}

@app.get("/api/keys")
def list_keys(u=Depends(current_user)):
    with db_lock, db() as c:
        rows = c.execute("""SELECT k.id, k.name, k.key, k.created_at, k.group_id,
                                   g.name AS model_name, g.alias AS model_alias,
                                   IFNULL(SUM(l.prompt_tokens+l.completion_tokens),0) AS used
                            FROM keys k LEFT JOIN usage_log l ON l.key_id=k.id
                                 LEFT JOIN model_groups g ON g.id=k.group_id
                            WHERE k.user_id=? AND k.revoked=0 GROUP BY k.id""", (u["id"],)).fetchall()
    return [dict(r) for r in rows]

@app.delete("/api/keys/{kid}")
def revoke_key(kid: int, u=Depends(current_user)):
    with db_lock, db() as c:
        c.execute("UPDATE keys SET revoked=1 WHERE id=? AND user_id=?", (kid, u["id"]))
        c.commit()
    return {"ok": True}

def user_by_apikey(key: str):
    with db_lock, db() as c:
        row = c.execute("""SELECT u.*, k.id AS key_id, k.group_id FROM keys k JOIN users u ON u.id=k.user_id
                           WHERE k.key=? AND k.revoked=0""", (key,)).fetchone()
    return dict(row) if row else None

# ---------------- LLM 代理 ----------------
rr = [0]  # 轮询指针（负载打平/无指标时兜底）
from urllib.parse import urlsplit

def backend_score(url: str):
    """从采样器的实时指标算负载分数: 排队权重最高, 其次运行中, KV 缓存做微调。无数据返回 None。"""
    host = urlsplit(url).hostname
    for st in NODE_STATUS.values():
        if st.get("ip") == host:
            v = st.get("vllm") or {}
            if v.get("online") and v.get("running") is not None:
                return (v.get("waiting") or 0) * 2 + v.get("running") + (v.get("kv_pct") or 0) / 1000.0
            return None
    return None

def pick_backend(backends, exclude=()):
    """负载感知选机: 双方指标齐全时选分数最低的, 分数接近(相差<0.5)视为同忙闲、内部轮询保持均衡;
    指标缺失的机器视为状态未知、不劣于已知最忙, 仍参与轮询(真实可用性由故障切换兜底)。"""
    cands = [b for b in backends if b not in exclude] or list(backends)
    scored = [(backend_score(b), b) for b in cands]
    avail = [s for s, _ in scored if s is not None]
    if avail:
        best = min(avail)
        near = [b for s, b in scored if s is None or s <= best + 0.5]
    else:
        near = cands
    rr[0] = (rr[0] + 1) % len(near)
    return near[rr[0] % len(near)]

def log_usage(u, model, backend, pt, ct):
    with db_lock, db() as c:
        c.execute("INSERT INTO usage_log(user_id, key_id, model, backend, prompt_tokens, completion_tokens) VALUES(?,?,?,?,?,?)",
                  (u["id"], u.get("key_id"), str(model or ""), backend.split("//")[1].split(":")[0], pt, ct))
        c.commit()

@app.get("/v1/models")
def models_list(request: Request):
    auth = request.headers.get("Authorization", "")
    if not auth.startswith("Bearer sk-") or not user_by_apikey(auth[7:]):
        raise HTTPException(401, "无效的 API Key")
    return {"object": "list",
            "data": [{"id": g["alias"], "object": "model", "created": 0, "owned_by": "llm-platform"}
                     for g in GROUPS.values()]}

@app.post("/v1/chat/completions")
async def proxy(request: Request):
    auth = request.headers.get("Authorization", "")
    if not auth.startswith("Bearer sk-"):
        raise HTTPException(401, "无效的 API Key")
    u = user_by_apikey(auth[7:])
    if not u:
        raise HTTPException(401, "无效的 API Key")
    g = GROUPS.get(u.get("group_id"))
    if not g:
        raise HTTPException(401, "该令牌未绑定模型，请重新申请")
    body = await request.json()
    if body.get("model") != g["alias"]:
        raise HTTPException(400, f"该令牌仅用于模型 {g['alias']}，请更换模型名或使用对应令牌")

    tried = []
    for _ in range(len(g["backends"]) or 1):
        backend = pick_backend(g["backends"], exclude=tried)
        if backend in tried: continue
        tried.append(backend)
        is_stream = bool(body.get("stream"))
        if is_stream:
            body.setdefault("stream_options", {}).setdefault("include_usage", True)
        client = httpx.AsyncClient(timeout=httpx.Timeout(600, connect=10))
        try:
            req = client.build_request("POST", backend + "/v1/chat/completions",
                                       json=body,
                                       headers={"Authorization": "Bearer sk-local-vllm"})
            resp = await client.send(req, stream=True)
        except Exception:
            await client.aclose()
            continue
        if resp.status_code >= 500:
            await resp.aclose(); await client.aclose(); continue
        if resp.status_code >= 400:  # 客户端错误(含流式)原样返回, 不再转流
            data = await resp.aread()
            status, ctype = resp.status_code, resp.headers.get("content-type", "application/json")
            await resp.aclose(); await client.aclose()
            return Response(content=data, status_code=status, media_type=ctype)

        if not is_stream:
            data = await resp.aread()
            status, ctype = resp.status_code, resp.headers.get("content-type", "application/json")
            await resp.aclose(); await client.aclose()
            if status == 200:
                try:
                    usage = (json.loads(data).get("usage") or {})
                    log_usage(u, body.get("model"), backend,
                              usage.get("prompt_tokens", 0), usage.get("completion_tokens", 0))
                except Exception:
                    pass
            return Response(content=data, status_code=status, media_type=ctype)

        async def gen():
            pt = ct = 0
            buf = b""
            def feed(line: bytes):
                nonlocal pt, ct
                line = line.strip()
                if not line.startswith(b"data:"): return
                payload = line[5:].strip()
                if not payload or payload == b"[DONE]": return
                try:
                    usage = (json.loads(payload).get("usage") or {})
                    if usage.get("completion_tokens"):
                        pt = usage.get("prompt_tokens", pt); ct = usage["completion_tokens"]
                except Exception:
                    pass
            try:
                async for chunk in resp.aiter_bytes():
                    buf += chunk
                    while b"\n" in buf:
                        line, buf = buf.split(b"\n", 1)
                        feed(line)
                    yield chunk
                if buf.strip(): feed(buf)
            finally:
                if pt or ct:
                    try: log_usage(u, body.get("model"), backend, pt, ct)
                    except Exception: pass
                await resp.aclose(); await client.aclose()
        return StreamingResponse(gen(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})
    raise HTTPException(502, "所有后端不可用")

# ---------------- 统计与监控（root） ----------------
@app.get("/api/stats")
def stats(u=Depends(current_user)):
    require_root(u)
    with db_lock, db() as c:
        users = c.execute("""SELECT u.username, u.display_name, u.role, u.last_login,
                                    IFNULL(SUM(l.prompt_tokens),0) pt,
                                    IFNULL(SUM(l.completion_tokens),0) ct,
                                    COUNT(l.id) calls
                             FROM users u LEFT JOIN usage_log l ON l.user_id=u.id
                             GROUP BY u.id ORDER BY pt+ct DESC""").fetchall()
        daily = c.execute("""SELECT date(created_at) d, SUM(prompt_tokens) pt, SUM(completion_tokens) ct
                             FROM usage_log GROUP BY d ORDER BY d DESC LIMIT 14""").fetchall()
    return {"users": [dict(r) for r in users], "daily": [dict(r) for r in daily]}

@app.get("/api/stats/export")
def stats_export(u=Depends(current_user)):
    require_root(u)
    with db_lock, db() as c:
        users = c.execute("""SELECT u.username, u.display_name, u.role,
                                    IFNULL(SUM(l.prompt_tokens),0) pt,
                                    IFNULL(SUM(l.completion_tokens),0) ct,
                                    COUNT(l.id) calls
                             FROM users u LEFT JOIN usage_log l ON l.user_id=u.id
                             GROUP BY u.id ORDER BY pt+ct DESC""").fetchall()
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["用户", "账号", "角色", "调用", "输入 tokens", "输出 tokens"])
    for r in users:
        w.writerow([r["display_name"] or r["username"], r["username"],
                    "管理员" if r["role"] == "root" else "用户", r["calls"], r["pt"], r["ct"]])
    # utf-8-sig 带 BOM, 保证 Excel 直接打开中文不乱码
    return Response(content=buf.getvalue().encode("utf-8-sig"), media_type="text/csv",
                    headers={"Content-Disposition": "attachment; filename=usage-stats.csv"})

class RoleReq(BaseModel):
    role: str

@app.put("/api/users/{username}/role")
def set_user_role(username: str, req: RoleReq, u=Depends(current_user)):
    require_root(u)
    if req.role not in ("user", "root"):
        raise HTTPException(400, "角色只能是 user 或 root")
    if username == u["username"]:
        raise HTTPException(400, "不能修改自己的角色")
    with db_lock, db() as c:
        if not c.execute("SELECT 1 FROM users WHERE username=?", (username,)).fetchone():
            raise HTTPException(404, "用户不存在")
        c.execute("UPDATE users SET role=? WHERE username=?", (req.role, username))
        c.commit()
    return {"ok": True}

@app.get("/api/nodes")
def nodes(u=Depends(current_user)):
    require_root(u)
    out = []
    for nid, name, ip in list_nodes():
        st = dict(NODE_STATUS.get(nid, {}))
        st.update({"id": nid, "name": name, "ip": ip})
        out.append(st)
    return {"nodes": out}

class NodeReq(BaseModel):
    name: str
    ip: str

def check_node(name: str, ip: str):
    name, ip = name.strip(), ip.strip()
    if not name or len(name) > 40:
        raise HTTPException(400, "名称不能为空且不超过 40 字")
    if not re.match(r"^[0-9a-zA-Z.-]+$", ip or ""):
        raise HTTPException(400, "IP/主机名不合法")
    return name, ip

@app.get("/api/nodes/config")
def nodes_config(u=Depends(current_user)):
    require_root(u)
    return {"nodes": [{"id": nid, "name": n, "ip": ip} for nid, n, ip in list_nodes()]}

@app.post("/api/nodes/config")
def node_add(req: NodeReq, u=Depends(current_user)):
    require_root(u)
    name, ip = check_node(req.name, req.ip)
    with db_lock, db() as c:
        try:
            c.execute("INSERT INTO nodes(name, ip) VALUES(?,?)", (name, ip)); c.commit()
        except sqlite3.IntegrityError:
            raise HTTPException(400, f"节点 {ip} 已存在")
    return {"ok": True}

@app.put("/api/nodes/config/{nid}")
def node_update(nid: int, req: NodeReq, u=Depends(current_user)):
    require_root(u)
    name, ip = check_node(req.name, req.ip)
    with db_lock, db() as c:
        if not c.execute("SELECT 1 FROM nodes WHERE id=?", (nid,)).fetchone():
            raise HTTPException(404, "节点不存在")
        try:
            c.execute("UPDATE nodes SET name=?, ip=? WHERE id=?", (name, ip, nid)); c.commit()
        except sqlite3.IntegrityError:
            raise HTTPException(400, f"节点 {ip} 已存在")
    return {"ok": True}

@app.delete("/api/nodes/config/{nid}")
def node_del(nid: int, u=Depends(current_user)):
    require_root(u)
    with db_lock, db() as c:
        c.execute("DELETE FROM nodes WHERE id=?", (nid,)); c.commit()
    SAMPLES.pop(nid, None); NODE_STATUS.pop(nid, None)
    return {"ok": True}

# ---------------- node_exporter 远程部署 ----------------
NE_VERSION = "1.8.2"
CACHE_DIR = os.getenv("CACHE_DIR", os.path.join(os.path.dirname(os.path.abspath(__file__)), "node_exporter_cache"))
NE_FALLBACK_URL = "https://github.com/prometheus/node_exporter/releases/download/v{v}/node_exporter-{v}.linux-{arch}.tar.gz"

def ensure_node_exporter(arch: str) -> str:
    """确保平台本机缓存了对应架构的 node_exporter 可执行文件(目标机无需外网)。
    缓存优先; 缺失时尝试从 github 下载解包(内网环境可能失败, 可手动放置二进制到缓存目录)。"""
    path = os.path.join(CACHE_DIR, f"node_exporter-{NE_VERSION}.linux-{arch}")
    if os.path.exists(path) and os.path.getsize(path) > 5_000_000:
        return path
    os.makedirs(CACHE_DIR, exist_ok=True)
    import tarfile, tempfile
    url = NE_FALLBACK_URL.format(v=NE_VERSION, arch=arch)
    try:
        with httpx.stream("GET", url, timeout=httpx.Timeout(300, connect=15), follow_redirects=True) as r:
            r.raise_for_status()
            tmp = os.path.join(tempfile.gettempdir(), f"ne-{NE_VERSION}-{arch}.tar.gz")
            with open(tmp, "wb") as f:
                for chunk in r.iter_bytes(65536):
                    f.write(chunk)
        with tarfile.open(tmp) as tf:
            member = [m for m in tf.getmembers() if m.name.endswith("/node_exporter")][0]
            with open(path, "wb") as f:
                f.write(tf.extractfile(member).read())
        os.remove(tmp)
        if os.path.getsize(path) > 5_000_000:
            return path
        raise HTTPException(502, "下载的 node_exporter 文件异常")
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(502, f"node_exporter 获取失败({e})；请在 {CACHE_DIR} 手动放置 "
                                 f"node_exporter-{NE_VERSION}.linux-{arch} 后重试")

NE_INSTALL_SH = """#!/bin/bash
set -e
install -m 0755 /tmp/ne_install/node_exporter /usr/local/bin/node_exporter
if command -v systemctl >/dev/null 2>&1; then
cat > /etc/systemd/system/node_exporter.service <<'UNIT'
[Unit]
Description=Prometheus node_exporter
After=network.target

[Service]
ExecStart=/usr/local/bin/node_exporter --web.listen-address=:9100
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
UNIT
systemctl daemon-reload
systemctl enable node_exporter >/dev/null 2>&1 || true
systemctl restart node_exporter
else
pkill -f 'node_exporter --web' || true
nohup /usr/local/bin/node_exporter --web.listen-address=:9100 >/var/log/node_exporter.log 2>&1 &
sleep 1
fi
echo INSTALL-DONE
"""

class DeployReq(BaseModel):
    name: str
    ip: str
    ssh_user: str
    ssh_password: str

@app.post("/api/nodes/deploy")
def deploy_node(req: DeployReq, u=Depends(current_user)):
    """SSH 登录目标机自动部署 node_exporter, 验证 9100 后写入监控。凭据仅本次使用, 不落库。"""
    require_root(u)
    name, ip = check_node(req.name, req.ip)
    log = []

    # 目标机已在跑则跳过安装
    try:
        already = "node_cpu_seconds_total" in httpx.get(f"http://{ip}:9100/metrics", timeout=4).text
    except Exception:
        already = False
    if already:
        log.append("目标机 node_exporter 已在运行，跳过安装")
    else:
        try:
            import paramiko
        except ImportError:
            raise HTTPException(500, "服务端缺少 paramiko，请重新构建镜像")
        try:
            cli = paramiko.SSHClient()
            cli.set_missing_host_key_policy(paramiko.AutoAddPolicy())
            cli.connect(ip, username=req.ssh_user, password=req.ssh_password,
                        timeout=10, look_for_keys=False, allow_agent=False)
        except Exception as e:
            raise HTTPException(400, f"SSH 连接失败: {e}")
        try:
            def run(cmd, feed_pw=False, tmo=180):
                full = f"sudo -S -p '' {cmd}" if feed_pw else cmd
                si, so, se = cli.exec_command(full, timeout=tmo)
                if feed_pw:
                    si.write(req.ssh_password + "\n"); si.channel.shutdown_write()
                out = so.read().decode(errors="ignore")
                err = se.read().decode(errors="ignore")
                return so.channel.recv_exit_status(), out, err

            rc, out, _ = run("id -u; uname -m")
            parts = out.split()
            is_root = bool(parts) and parts[0] == "0"
            arch_raw = parts[1] if len(parts) > 1 else ""
            arch = {"x86_64": "amd64", "aarch64": "arm64"}.get(arch_raw)
            if not arch:
                raise HTTPException(400, f"不支持的目标机架构: {arch_raw or '未知'}")
            log.append(f"SSH 登录成功（{'root' if is_root else req.ssh_user + ' + sudo'}，{arch_raw}）")

            local_bin = ensure_node_exporter(arch)
            log.append(f"推送 node_exporter 二进制（{round(os.path.getsize(local_bin)/2**20, 1)} MB）")
            run("rm -rf /tmp/ne_install && mkdir -p /tmp/ne_install")
            sftp = cli.open_sftp()
            sftp.put(local_bin, "/tmp/ne_install/node_exporter")
            with sftp.open("/tmp/ne_install/install.sh", "w") as f:
                f.write(NE_INSTALL_SH)
            sftp.close()
            rc, out, err = run("bash /tmp/ne_install/install.sh", feed_pw=not is_root)
            if rc != 0:
                raise HTTPException(500, "安装脚本失败: " + (err.strip() or out.strip())[:300])
            log.append("node_exporter 已安装并启动（systemd 托管，开机自启）")
            run("rm -rf /tmp/ne_install")
        finally:
            cli.close()

    # 从平台回读 9100 验证
    ok9100 = False
    for _ in range(8):
        try:
            if "node_cpu_seconds_total" in httpx.get(f"http://{ip}:9100/metrics", timeout=4).text:
                ok9100 = True; break
        except Exception:
            pass
        time.sleep(2)
    if not ok9100:
        raise HTTPException(500, "安装已执行但 9100 指标验证失败，请检查目标机防火墙")
    log.append("9100 指标验证通过")

    with db_lock, db() as c:
        existed = c.execute("SELECT id FROM nodes WHERE ip=?", (ip,)).fetchone()
        if existed:
            c.execute("UPDATE nodes SET name=? WHERE id=?", (name, existed["id"]))
        else:
            c.execute("INSERT INTO nodes(name, ip) VALUES(?,?)", (name, ip))
        c.commit()
    log.append("已加入节点监控" + ("（同名 IP 已存在，更新了名称）" if existed else "，约 15-30 秒后出图"))
    return {"ok": True, "log": log}

@app.get("/api/my-usage")
def my_usage(u=Depends(current_user)):
    with db_lock, db() as c:
        rows = c.execute("""SELECT model, backend, prompt_tokens pt, completion_tokens ct, created_at
                            FROM usage_log WHERE user_id=? ORDER BY id DESC LIMIT 200""", (u["id"],)).fetchall()
        total = c.execute("""SELECT COUNT(*) calls, IFNULL(SUM(prompt_tokens),0) pt,
                                    IFNULL(SUM(completion_tokens),0) ct
                             FROM usage_log WHERE user_id=?""", (u["id"],)).fetchone()
        daily = c.execute("""SELECT date(created_at) d, SUM(prompt_tokens) pt, SUM(completion_tokens) ct
                             FROM usage_log WHERE user_id=? GROUP BY d ORDER BY d DESC LIMIT 14""",
                          (u["id"],)).fetchall()
        models = c.execute("""SELECT model, COUNT(*) calls, SUM(prompt_tokens) pt, SUM(completion_tokens) ct
                              FROM usage_log WHERE user_id=? GROUP BY model ORDER BY pt+ct DESC""",
                           (u["id"],)).fetchall()
    return {"rows": [dict(r) for r in rows], "total": dict(total),
            "daily": [dict(r) for r in daily], "models": [dict(r) for r in models]}

# ---------------- 模型分组管理 ----------------
@app.get("/api/models")
def models_public(u=Depends(current_user)):
    return {"models": [{"id": g["id"], "name": g["name"], "alias": g["alias"]} for g in GROUPS.values()]}

class GroupReq(BaseModel):
    name: str
    alias: str
    backends: str  # 多个后端用换行或逗号分隔

def check_group(req: GroupReq):
    name = req.name.strip()
    alias = req.alias.strip()
    if not name or len(name) > 40:
        raise HTTPException(400, "名称不能为空且不超过 40 字")
    if not re.match(r"^[0-9a-zA-Z][0-9a-zA-Z._-]*$", alias or ""):
        raise HTTPException(400, "模型名只能包含字母数字点横线下划线")
    bes = [b.strip() for b in re.split(r"[\n,]+", req.backends or "") if b.strip()]
    for b in bes:
        if not re.match(r"^https?://[0-9a-zA-Z.:-]+/?$", b):
            raise HTTPException(400, f"后端地址不合法: {b}")
    if not bes:
        raise HTTPException(400, "至少填写一个后端地址")
    return name, alias, json.dumps(bes)

@app.get("/api/models-config")
def groups_config(u=Depends(current_user)):
    require_root(u)
    with db_lock, db() as c:
        rows = c.execute("SELECT id, name, alias, backends FROM model_groups ORDER BY id").fetchall()
    return {"models": [{"id": r["id"], "name": r["name"], "alias": r["alias"],
                        "backends": "\n".join(json.loads(r["backends"]))} for r in rows]}

@app.post("/api/models-config")
def group_add(req: GroupReq, u=Depends(current_user)):
    require_root(u)
    name, alias, backends = check_group(req)
    with db_lock, db() as c:
        try:
            c.execute("INSERT INTO model_groups(name, alias, backends) VALUES(?,?,?)", (name, alias, backends))
            c.commit()
        except sqlite3.IntegrityError:
            raise HTTPException(400, f"模型名 {alias} 已存在")
    reload_groups()
    return {"ok": True}

@app.put("/api/models-config/{gid}")
def group_update(gid: int, req: GroupReq, u=Depends(current_user)):
    require_root(u)
    name, alias, backends = check_group(req)
    with db_lock, db() as c:
        if not c.execute("SELECT 1 FROM model_groups WHERE id=?", (gid,)).fetchone():
            raise HTTPException(404, "模型不存在")
        try:
            c.execute("UPDATE model_groups SET name=?, alias=?, backends=? WHERE id=?", (name, alias, backends, gid))
            c.commit()
        except sqlite3.IntegrityError:
            raise HTTPException(400, f"模型名 {alias} 已存在")
    reload_groups()
    return {"ok": True}

@app.delete("/api/models-config/{gid}")
def group_del(gid: int, u=Depends(current_user)):
    require_root(u)
    with db_lock, db() as c:
        if c.execute("SELECT COUNT(*) FROM keys WHERE group_id=? AND revoked=0", (gid,)).fetchone()[0] > 0:
            raise HTTPException(400, "仍有用户持有该模型的有效令牌，请先让他们吊销")
        c.execute("DELETE FROM model_groups WHERE id=?", (gid,)); c.commit()
    reload_groups()
    return {"ok": True}

# ---------------- 前端 ----------------
@app.get("/")
def index():
    return FileResponse(os.path.join(os.path.dirname(os.path.abspath(__file__)), "static", "index.html"))

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=PORT)
