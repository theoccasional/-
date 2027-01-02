#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Pikafish 私有云引擎服务（单端口 HTTP + 纯 UCI WebSocket）
================================================================
四重锁，保证只有设计者本人能用：
  锁1 账号 + 密码         HTTP Basic / WS 首帧鉴权
  锁2 客户端密钥 CLIENT_KEY  X-Client-Key 头（APK 内置，源码包内为占位符）
  锁3 设备指纹绑定         X-Device-Id，首次登记，之后只认已登记设备
  锁4 并发会话上限        默认 8 个已鉴权会话共享同一台引擎（命令串行、输出按会话路由），
                          设 MAX_SESSIONS=1 可退回单会话顶替模式
另：引擎与权重只在本机运行，不提供任何文件下载接口。
"""
import os, sys, json, time, hmac, base64, hashlib, threading, subprocess, queue, asyncio, uuid, platform, struct
from pathlib import Path
from collections import OrderedDict

from fastapi import FastAPI, Request, WebSocket, WebSocketDisconnect, HTTPException, Header, Depends
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.status import HTTP_401_UNAUTHORIZED, HTTP_403_FORBIDDEN

BASE = Path(__file__).resolve().parent
# 引擎目录允许用环境变量覆盖（方便测试多平台混合目录）；默认 engine/
ENGINE_DIR = Path(os.environ.get("PIKAFISH_ENGINE_DIR") or (BASE / "engine"))
ENGINE_BIN = ENGINE_DIR / "pikafish"
WEIGHT_FILE = ENGINE_DIR / "pikafish.nnue"
SITE_DIR = BASE / "site"
CONFIG_FILE = BASE / "config.json"
STATE_FILE = BASE / "state.json"

# ---------- 配置 ----------
cfg = {}
if CONFIG_FILE.exists():
    cfg = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
ACCOUNT = os.environ.get("ACCOUNT") or cfg.get("DEVELOPER_ACCOUNT", "")
PASSWORD = os.environ.get("PASSWORD") or cfg.get("DEVELOPER_PASSWORD", "")
CLIENT_KEY = os.environ.get("CLIENT_KEY") or cfg.get("CLIENT_KEY", "")
ADMIN_TOKEN = os.environ.get("ADMIN_TOKEN") or cfg.get("ADMIN_TOKEN", "")
DEVICE_LOCK = (os.environ.get("DEVICE_LOCK", "") or str(cfg.get("DEVICE_LOCK", False))).lower() in ("1", "true", "yes", "on")
# ★ 多会话共享同一台引擎：默认 8，主对弈/学棋/挑战/复盘/解说可同时连云不互顶；
#   设 MAX_SESSIONS=1 可退回旧版「单会话顶掉旧连接」行为。
MAX_SESSIONS = int(os.environ.get("MAX_SESSIONS") or cfg.get("MAX_CONCURRENT_SESSIONS", 8))

# ---------- 持久化状态：已登记设备 / 封禁 / 密码 ----------
state = {"devices": OrderedDict(), "banned": []}
if STATE_FILE.exists():
    try:
        state.update(json.loads(STATE_FILE.read_text(encoding="utf-8")))
    except Exception:
        pass
state_lock = threading.RLock()


def save_state():
    with state_lock:
        tmp = STATE_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, STATE_FILE)


def eq(a: str, b: str) -> bool:
    return bool(a) and hmac.compare_digest(str(a).encode("utf-8"), str(b).encode("utf-8"))


def verify_credential(account: str, password: str, client_key: str, device_id: str):
    """返回 (ok, reason, is_new_device)"""
    # ★ 账号/密码留空 = 不校验（自己用、不想设密码的场合）
    if ACCOUNT or PASSWORD:
        if not (eq(account, ACCOUNT) and eq(password, PASSWORD)):
            return False, "账号或密码错误", False
    # ★ 普通爱好者自建：config 里 CLIENT_KEY 留空 = 不做客户端密钥校验
    if CLIENT_KEY and not eq(client_key, CLIENT_KEY):
        return False, "客户端密钥无效", False
    if device_id and len(device_id) > 128:
        return False, "设备指纹无效", False
    if not device_id and not DEVICE_LOCK:
        # 普通爱好者自建：没勾设备锁且客户端未带指纹 → 直接放行
        return True, "ok", False
    if not device_id:
        return False, "设备指纹缺失", False
    with state_lock:
        if device_id in state["banned"]:
            return False, "该设备已被封禁", False
        is_new = device_id not in state["devices"]
        if DEVICE_LOCK and is_new and len(state["devices"]) > 0:
            # 设备锁开启且已有绑定设备：陌生设备一律拒绝
            return False, "未登记设备：此账号已绑定其他设备", False
        if not is_new:
            state["devices"][device_id]["last_seen"] = int(time.time())
            save_state()
        # is_new 且尚无绑定设备 → 允许首次自动登记（由调用方 register_device 落盘）
        return True, "ok", is_new


def register_device(device_id: str, label: str = ""):
    with state_lock:
        state["devices"][device_id] = {
            "first_seen": int(time.time()),
            "last_seen": int(time.time()),
            "label": label[:80],
        }
        save_state()


def activate_session(device_id: str):
    """单会话独占：顶掉旧会话，返回被顶掉的连接集合"""
    with state_lock:
        old = list(SESSION_SOCKETS.keys())
        for k, ws in list(SESSION_SOCKETS.items()):
            if k != device_id:
                try:
                    SESSION_SOCKETS[k] = None
                except Exception:
                    pass
        return old


SESSION_SOCKETS = {}   # device_id -> websocket (活跃会话)
SESSION_LOCK = threading.Lock()


def basic_of(header: str):
    if not header.startswith("Basic "):
        return None, None
    try:
        raw = base64.b64decode(header[6:].strip()).decode("utf-8")
        a, p = raw.split(":", 1)
        return a, p
    except Exception:
        return None, None


def require_auth(authorization: str = Header(default=""),
                 x_account: str = Header(default=""),
                 x_password: str = Header(default=""),
                 x_client_key: str = Header(default=""),
                 x_device_id: str = Header(default="")):
    acc, pwd = basic_of(authorization)
    if x_account or x_password:
        acc, pwd = x_account, x_password
    ok, reason, is_new = verify_credential(acc or "", pwd or "", x_client_key, x_device_id)
    if not ok:
        raise HTTPException(status_code=HTTP_401_UNAUTHORIZED, detail=reason)
    if is_new and DEVICE_LOCK:
        # HTTP 首次调用也登记（通常 WS 先登记）
        register_device(x_device_id)


# ---------- UCI 引擎 ----------
_ELF_MACHINE_BY_ARCH = {
    "x86_64": 0x3E, "amd64": 0x3E,
    "aarch64": 0xB7, "arm64": 0xB7,
    "armv7l": 0x28, "armv6l": 0x28, "arm": 0x28,
    "i386": 0x03, "i686": 0x03, "x86": 0x03,
    "riscv64": 0xF3, "loongarch64": 0x102,
}
_ELF_SKIP_EXT = {".exe", ".dll", ".so", ".dylib", ".apk", ".dmg", ".zip", ".7z", ".rar", ".nnue", ".bin.gz"}


def _is_elf_for_this_host(p: Path) -> bool:
    """只认能在本机跑的 ELF：Linux/Android 都是 ELF，但架构不同（x86-64 vs arm64）；
    Windows .exe(PE)、macOS(Mach-O)、.apk/.so/权重一律跳过。"""
    if p.suffix.lower() in _ELF_SKIP_EXT or p.stat().st_size < 500_000:
        return False
    try:
        with open(p, "rb") as f:
            hdr = f.read(64)
    except Exception:
        return False
    if len(hdr) < 20 or hdr[:4] != b"\x7fELF":
        return False
    if hdr[5] == 2:  # 大端 ELF
        machine = struct.unpack(">H", hdr[18:20])[0]
    else:
        machine = struct.unpack("<H", hdr[18:20])[0]
    arch = (platform.machine() or "").lower()
    want = _ELF_MACHINE_BY_ARCH.get(arch)
    if want is None:
        return True  # 未知宿主架构：只要是 ELF 就收
    return machine == want


def _iter_engine_files():
    try:
        for p in ENGINE_DIR.rglob("*"):
            if p.is_file():
                yield p
    except Exception:
        return


def _resolve_engine_bin() -> Path:
    """★ 鲁棒性：不挑系统、不挑名字、不挑目录层级 —— 只要 engine/ 里有能在本机跑的引擎就选它。
    用户把整包 Windows(.exe) / macOS / Android(arm64) / Linux(x86-64) / 权重 全丢进 engine/，
    这里按 ELF 魔数 + 本机 CPU 架构自动挑出 Linux x86-64 可执行文件，优先文件名带 linux 的。"""
    if _is_elf_for_this_host(ENGINE_BIN) if ENGINE_BIN.exists() else False:
        return ENGINE_BIN
    elfs = [p for p in _iter_engine_files() if _is_elf_for_this_host(p)]
    if not elfs:
        return ENGINE_BIN
    def rank(p: Path):
        nm = p.name.lower()
        full = str(p).lower()
        return (
            0 if "linux" in nm or "/linux" in full else 1,
            0 if "pikafish" in nm else 1,
            -p.stat().st_size,
        )
    elfs.sort(key=rank)
    return elfs[0]


def _resolve_weight_file() -> Path:
    """★ 鲁棒性：优先 pikafish.nnue，找不到就取 engine/（含子目录）下任意 NNUE 权重（取最大的那份）。"""
    if WEIGHT_FILE.exists():
        return WEIGHT_FILE
    nns = []
    for p in _iter_engine_files():
        nm = p.name.lower()
        if p.suffix.lower() == ".nnue" or "nnue" in nm:
            nns.append(p)
    if not nns:
        return WEIGHT_FILE
    nns.sort(key=lambda p: (0 if p.name.lower() == "pikafish.nnue" else 1,
                            0 if "pikafish" in p.name.lower() else 1,
                            -p.stat().st_size))
    return nns[0]


class UciEngine:
    def __init__(self):
        self._lock = threading.RLock()
        self.proc = None
        self.lines = queue.Queue()
        self.version = "unknown"
        self.weight_info = ""
        self.weight_sha = ""
        self.ready = False
        self.bin_path = _resolve_engine_bin()
        self.weight_path = _resolve_weight_file()
        self._start()

    def _start(self):
        if self.proc and self.proc.poll() is None:
            return
        self.bin_path = _resolve_engine_bin()
        self.weight_path = _resolve_weight_file()
        if not self.bin_path.exists() or not self.weight_path.exists():
            raise RuntimeError("引擎二进制或权重缺失")
        try:
            os.chmod(self.bin_path, 0o755)
        except Exception:
            pass
        sha = hashlib.sha256()
        with open(self.weight_path, "rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                sha.update(chunk)
        self.weight_sha = sha.hexdigest()
        self.proc = subprocess.Popen(
            [str(self.bin_path)], cwd=str(self.bin_path.parent),
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, bufsize=1, encoding="utf-8", errors="replace",
        )
        threading.Thread(target=self._read_loop, daemon=True).start()
        self._raw("uci", expect="uciok", timeout=30)
        # 显式指定同目录所选权重（文件名/子目录不同也能配对；引擎与权重必须同版本）
        self._raw(f"setoption name EvalFile value {self.weight_path.resolve()}", expect=None)
        self._raw("isready", expect="readyok", timeout=120)
        self.ready = True

    def _read_loop(self):
        try:
            for line in self.proc.stdout:
                self.lines.put(line.rstrip("\r\n"))
        finally:
            self.lines.put("__EOF__")

    def _raw(self, cmd: str, expect=None, timeout=300.0):
        self._ensure_alive()
        out = []
        if expect:
            while True:
                try:
                    self.lines.get_nowait()
                except queue.Empty:
                    break
        try:
            self.proc.stdin.write(cmd + "\n")
            self.proc.stdin.flush()
        except Exception as e:
            self.ready = False
            raise RuntimeError(f"引擎写入失败: {e}")
        if not expect:
            return out
        deadline = time.monotonic() + timeout
        while True:
            remain = deadline - time.monotonic()
            if remain <= 0:
                raise TimeoutError(f"等待 {expect} 超时")
            try:
                line = self.lines.get(timeout=remain)
            except queue.Empty:
                raise TimeoutError(f"等待 {expect} 超时")
            if line == "__EOF__":
                self.ready = False
                raise RuntimeError("引擎进程已退出")
            out.append(line)
            if line.startswith("id name "):
                self.version = line[len("id name "):].strip()
            if "NNUE evaluation using" in line:
                self.weight_info = line.strip()
            if line == expect or line.startswith(expect + " "):
                return out

    def _ensure_alive(self):
        if self.proc is None or self.proc.poll() is not None:
            self.ready = False
            self._start()

    def command(self, line: str, timeout=300.0):
        """单条 UCI 命令 -> 输出行列表"""
        line = line.strip()
        if not line:
            return []
        low = line.lower()
        if low == "quit":
            return ["info string quit ignored on cloud engine"]
        if low.startswith("setoption name evalfile"):
            return ["info string EvalFile is locked to bundled pikafish.nnue"]
        with self._lock:
            expect = "uciok" if low == "uci" else ("readyok" if low == "isready" else ("bestmove" if low.startswith("go") else None))
            try:
                return self._raw(line, expect=expect, timeout=timeout)
            except (RuntimeError, TimeoutError):
                self.ready = False
                try:
                    self._start()
                    return ["info string engine restarted"]
                except Exception as e:
                    return [f"info string engine error: {e}"]

    def push_raw(self, line: str):
        """原生 UCI 流：写一行，不等标记（由 stream 线程逐行回传）"""
        with self._lock:
            self._ensure_alive()
            try:
                self.proc.stdin.write(line + "\n")
                self.proc.stdin.flush()
            except Exception as e:
                raise RuntimeError(f"引擎写入失败: {e}")

    def status(self):
        return {
            "engine": self.version,
            "weight": self.weight_path.name,
            "weight_size": self.weight_path.stat().st_size if self.weight_path.exists() else 0,
            "weight_sha256": self.weight_sha,
            "weight_info": self.weight_info,
            "binary": self.bin_path.name,
            "ready": self.ready,
            "sessions": len([v for v in SESSION_SOCKETS.values() if v is not None]),
        }


ENGINE = UciEngine()
app = FastAPI(title="Pikafish Cloud Engine", docs_url=None, redoc_url=None, openapi_url=None)


# ---------- 登录页 ----------
@app.get("/admin", response_class=HTMLResponse)
async def index():
    return """<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>私有云引擎 · 开发者鉴权</title>
<style>
body{font-family:system-ui,-apple-system,sans-serif;background:#0f1115;color:#e8e8ea;margin:0;
min-height:100vh;display:flex;align-items:center;justify-content:center;padding:24px;box-sizing:border-box}
.card{width:100%;max-width:420px;background:#1a1d24;border:1px solid #2c313c;border-radius:16px;padding:28px}
h1{font-size:20px;margin:0 0 6px}p.sub{color:#98a0b0;font-size:13px;margin:0 0 20px}
label{display:block;font-size:13px;color:#b9c0ce;margin:14px 0 6px}
input{width:100%;box-sizing:border-box;padding:11px 13px;border-radius:9px;border:1px solid #343a47;
background:#12151b;color:#fff;font-size:15px;outline:none}input:focus{border-color:#d9483b}
button{width:100%;margin-top:20px;padding:12px;border:0;border-radius:9px;background:#d9483b;color:#fff;font-size:15px;font-weight:600;cursor:pointer}
#msg{margin-top:14px;font-size:13px;line-height:1.6;white-space:pre-wrap}
.ok{color:#6ee7a0}.err{color:#ff8a80}
pre{background:#12151b;border:1px solid #2c313c;border-radius:9px;padding:12px;overflow:auto;font-size:12px;color:#cfd6e4;margin-top:12px;display:none}
.lock{font-size:12px;color:#8b94a6;margin-top:16px;line-height:1.7;border-top:1px solid #2c313c;padding-top:12px}
</style></head><body><div class="card">
<h1>私有云引擎 · 开发者鉴权</h1>
<p class="sub">皮卡鱼云引擎 · 仅设计者本人使用</p>
<label>账号</label><input id="acc" autocomplete="username" placeholder="账号">
<label>密码</label><input id="pwd" type="password" autocomplete="current-password" placeholder="密码">
<label>客户端密钥</label><input id="key" type="password" placeholder="APK 内置密钥">
<label>设备指纹</label><input id="dev" placeholder="设备 ID">
<button id="go">验证并开放</button>
<div id="msg"></div><pre id="info"></pre>
<div class="lock">四重锁：账号密码 · 客户端密钥 · 设备指纹绑定 · 单会话独占。<br>
本页不提供引擎或权重下载，未通过鉴权一律 401。</div>
</div><script>
document.getElementById('go').onclick=async()=>{
  const H={'X-Account':document.getElementById('acc').value,'X-Password':document.getElementById('pwd').value,
           'X-Client-Key':document.getElementById('key').value,'X-Device-Id':document.getElementById('dev').value};
  const msg=document.getElementById('msg'), info=document.getElementById('info');
  try{
    const r=await fetch('/api/status',{headers:H});
    if(!r.ok){msg.className='err';msg.textContent='鉴权失败：'+((await r.json()).detail||r.status)+'';info.style.display='none';return;}
    const d=await r.json(); msg.className='ok';msg.textContent='✓ 鉴权通过，引擎已就绪：'+d.engine;
    info.style.display='block';
    info.textContent='WebSocket 原生 UCI：/uci\\n鉴权头：X-Account + X-Password + X-Client-Key + X-Device-Id\\n'
      +'引擎：'+d.engine+'\\n权重：'+d.weight+' ('+d.weight_size+' 字节)\\nSHA256：'+d.weight_sha256;
  }catch(e){msg.className='err';msg.textContent='网络错误：'+e;}
};
</script></body></html>"""


# ---------- 可选：同机托管有声书（把两本书放进 books/qingxin、books/zggm）----------
BOOKS_DIR = BASE / "books"
if BOOKS_DIR.exists():
    try:
        app.mount("/books", StaticFiles(directory=str(BOOKS_DIR)), name="books")
    except Exception as e:
        print("[books] mount failed:", e)


@app.get("/healthz")
async def healthz():
    # 不做鉴权：只回答"服务活着、引擎在位"，不泄露账号/权重
    try:
        st = ENGINE.status()
        return {"ok": True, "engine": st.get("engine"), "weight": bool(st.get("weight"))}
    except Exception as e:
        return JSONResponse({"ok": False, "error": str(e)[:200]}, status_code=500)


@app.get("/api/status")
async def api_status(_=Depends(require_auth)):
    return ENGINE.status()


@app.get("/api/engines", include_in_schema=False)
async def api_engines(x_account: str = Header(""), x_password: str = Header("")):
    """自制云「分类总包」探测：本服务是单引擎，返回空清单（不报 404）。"""
    return {"engines": []}


@app.post("/api/uci")
async def api_uci(request: Request, _=Depends(require_auth)):
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="需要 JSON 请求体")
    line = body.get("line") or body.get("cmd") or ""
    timeout = float(body.get("timeout", 300))
    if not isinstance(line, str) or len(line) > 4096:
        raise HTTPException(status_code=400, detail="命令非法")
    return {"ok": True, "echo": line, "lines": ENGINE.command(line, min(max(timeout, 1), 600))}


# ---------- 多会话共享一台引擎：全局唯一 stdout pump + 会话输出路由 ----------
# 关键：Pikafish 只有一个 stdout 队列，绝不能每个 WebSocket 各起一个 pump 抢行。
#   全局 pump 逐行读 ENGINE.lines，按 ROUTE 投递给当前发命令的那个会话；
#   UCI 命令通过全局 asyncio.Lock 串行，保证多界面同时连云也不串棋、不互顶。
SESSION_QUEUES = {}          # sid -> asyncio.Queue
ROUTE = {"sid": None, "event": None, "expect": None}
HUB_LOOP = None
HUB_LOCK = None


def _hub_pump():
    """全局唯一线程：把引擎 stdout 逐行路由给当前持有命令槽的会话。
    关键：uci / isready 这类命令必须等到 uciok / readyok 才释放命令槽，
    否则路由窗提前关闭会把 readyok 丢掉 → 客户端报「引擎就绪超时（readyok）」。"""
    while True:
        try:
            line = ENGINE.lines.get(timeout=0.5)
        except queue.Empty:
            continue
        if line == "__EOF__":
            break
        if line.startswith("id name "):
            ENGINE.version = line[len("id name "):].strip()
        if "NNUE evaluation using" in line:
            ENGINE.weight_info = line.strip()
        sid = ROUTE["sid"]
        expect = ROUTE["expect"]
        done = (
            (expect == "bestmove" and line.startswith("bestmove"))
            or (expect == "uciok" and line.startswith("uciok"))
            or (expect == "readyok" and line.startswith("readyok"))
        )
        if HUB_LOOP is not None and sid and sid in SESSION_QUEUES:
            try:
                HUB_LOOP.call_soon_threadsafe(SESSION_QUEUES[sid].put_nowait, line)
            except Exception:
                pass
        if done:
            ROUTE["sid"] = None
            ROUTE["expect"] = None
            ev = ROUTE["event"]
            ROUTE["event"] = None
            if ev is not None and HUB_LOOP is not None:
                try:
                    HUB_LOOP.call_soon_threadsafe(ev.set)
                except Exception:
                    pass


def _ensure_hub():
    global HUB_LOOP, HUB_LOCK
    if HUB_LOOP is None:
        HUB_LOOP = asyncio.get_running_loop()
        HUB_LOCK = asyncio.Lock()
        threading.Thread(target=_hub_pump, daemon=True).start()


@app.websocket("/uci")
async def uci_stream(ws: WebSocket):
    await ws.accept()
    hdr = ws.headers
    acc, pwd = basic_of(hdr.get("authorization", ""))
    if hdr.get("x-account") or hdr.get("x-password"):
        acc, pwd = hdr.get("x-account", ""), hdr.get("x-password", "")
    key = hdr.get("x-client-key", "")
    dev = hdr.get("x-device-id", "")
    ok, reason, is_new = verify_credential(acc or "", pwd or "", key, dev)
    if not ok:
        await ws.send_text(json.dumps({"auth": "failed", "reason": reason}))
        await ws.close(code=4401)
        return
    if is_new:
        register_device(dev, label=ws.client.host if ws.client else "")
    _ensure_hub()
    sid = dev + "#" + uuid.uuid4().hex[:8]   # 同一台手机的多个界面各自独立会话
    with SESSION_LOCK:
        active = [k for k, v in SESSION_SOCKETS.items() if v is not None]
        if MAX_SESSIONS <= 1:
            for k in active:
                old = SESSION_SOCKETS.get(k)
                try:
                    if old is not None:
                        await old.send_text("info string session replaced by newer login")
                        await old.close(code=4409)
                except Exception:
                    pass
                SESSION_SOCKETS[k] = None
                SESSION_QUEUES.pop(k, None)
        elif len(active) >= MAX_SESSIONS:
            await ws.send_text("info string too many concurrent sessions")
            await ws.close(code=4429)
            return
        SESSION_SOCKETS[sid] = ws
        SESSION_QUEUES[sid] = asyncio.Queue()
    await ws.send_text("uciok")

    out_q = SESSION_QUEUES[sid]
    active_flag = {"flag": True}

    async def sender():
        while active_flag["flag"]:
            try:
                line = await asyncio.wait_for(out_q.get(), timeout=0.5)
            except asyncio.TimeoutError:
                continue
            await ws.send_text(line)

    send_task = asyncio.create_task(sender())
    try:
        while True:
            cmd = await ws.receive_text()
            cmd = cmd.strip()
            if not cmd:
                continue
            if cmd.lower() == "quit":
                break
            # 全局命令串行 + 严格输出归属：
            #   go/stop 等 bestmove、uci 等 uciok、isready/setoption 等 readyok，
            #   拿到终止行才释放命令槽。setoption 后追加内部 isready 屏障，
            #   确保引擎回的 readyok 不会提前漏到客户端下一句 isready 之前被吞掉。
            async with HUB_LOCK:
                ev = asyncio.Event()
                low = cmd.lower()
                is_setoption = low.startswith("setoption")
                # ★ 2026-12-29：stop 绝不等待 bestmove —— 引擎空闲时收到 stop 不输出任何东西，
                #   旧版按 expect=bestmove 空等 15 秒，把同一会话后面的 isready/position/go
                #   全堵在命令槽外；客户端每步询招前都发 stop→isready，于是每步白等 15 秒，
                #   客户端步时预算先耗尽 → 空手 → 上层兜底「能吃子就吃子」→ 开局炮打马。
                #   （能跑到这里时命令槽本来就是空闲的；真正在搜的 go 会一直占着 HUB_LOCK。）
                expect = ("bestmove" if low.startswith("go")
                          else "uciok" if low == "uci"
                          else "readyok" if (low == "isready" or is_setoption) else None)
                wait_s = (90 if low.startswith("go") else 15 if expect
                          else 0.02 if low == "stop" else 0.15)
                ROUTE["sid"] = sid
                ROUTE["event"] = ev
                ROUTE["expect"] = expect
                ENGINE.push_raw(cmd)
                if is_setoption:
                    ENGINE.push_raw("isready")
                try:
                    await asyncio.wait_for(ev.wait(), timeout=wait_s)
                except asyncio.TimeoutError:
                    pass
                if ROUTE["sid"] == sid:
                    ROUTE["sid"] = None
                    ROUTE["event"] = None
                    ROUTE["expect"] = None
    except WebSocketDisconnect:
        pass
    except Exception:
        pass
    finally:
        active_flag["flag"] = False
        send_task.cancel()
        with SESSION_LOCK:
            if SESSION_SOCKETS.get(sid) is ws:
                SESSION_SOCKETS[sid] = None
            SESSION_QUEUES.pop(sid, None)


# ---------- 管理端点（仅 ADMIN_TOKEN）----------
@app.get("/api/admin")
async def api_admin(request: Request):
    token = request.headers.get("X-Admin-Token", "")
    if not eq(token, ADMIN_TOKEN):
        raise HTTPException(status_code=HTTP_403_FORBIDDEN, detail="管理令牌错误")
    action = request.query_params.get("action", "list")
    with state_lock:
        if action == "list":
            return {"devices": state["devices"], "banned": state["banned"],
                    "online": [k for k, v in SESSION_SOCKETS.items() if v is not None]}
        if action == "ban":
            d = request.query_params.get("device", "")
            if d and d not in state["banned"]:
                state["banned"].append(d)
                state["devices"].pop(d, None)
            save_state()
            return {"ok": True, "banned": state["banned"]}
        if action == "unban":
            d = request.query_params.get("device", "")
            state["banned"] = [x for x in state["banned"] if x != d]
            save_state()
            return {"ok": True, "banned": state["banned"]}
        if action == "clear_devices":
            state["devices"].clear()
            save_state()
            return {"ok": True}
        if action == "kick":
            with SESSION_LOCK:
                for k, v in list(SESSION_SOCKETS.items()):
                    if v is not None:
                        SESSION_SOCKETS[k] = None
            return {"ok": True}
    return {"ok": False}


# ---------- 同机托管静态介绍页（site/：皮卡鱼云引擎页面 + /assets/versions.json）----------
if SITE_DIR.exists():
    try:
        app.mount("/", StaticFiles(directory=str(SITE_DIR), html=True), name="site")
    except Exception as e:
        print("[site] mount failed:", e)


if __name__ == "__main__":
    import uvicorn
    port = int(os.environ.get("PORT", "3000"))
    print(f"[cloud] engine={ENGINE.version} bin={ENGINE.bin_path} weight={ENGINE.weight_path} "
          f"ready={ENGINE.ready} device_lock={DEVICE_LOCK} max_sessions={MAX_SESSIONS}", flush=True)
    uvicorn.run(app, host="0.0.0.0", port=port, log_level="warning")
