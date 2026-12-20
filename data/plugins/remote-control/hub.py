"""remote-control 协调中心：同一台电脑上全部 BAWCode 实例的统一远程入口。

由 remote-control 插件按需拉起的独立进程（ensure/spawn），只依赖标准库：
  - 对浏览器：唯一入口端口，承载 web/index.html、统一鉴权、实例列表与总览、
    聚合 SSE（/api/events）、跨实例待处理列表，并把 /api/i/<id>/... 转发给目标实例
  - 对实例：回环地址上的 /internal/*（X-Baw-Hub 内部密钥）受理注册/心跳/注销，
    并反向订阅各实例的 /api/events 做事件聚合；浏览器在线情况经
    /internal/presence 回推实例，实例自身的心跳不算浏览器在线
  - 在线实例全部退出后空闲 idle 秒自退出；不运行模型、不持有会话
  - 统一密钥存于状态目录 key.json：已有且未过期则沿用，否则继承拉起方密钥，再否则新生成

命令行：python hub.py --dir <状态目录> --port <端口> --bind <地址> --idle <秒> --web <页面目录>
"""

import argparse
import hashlib
import hmac
import http.client
import json
import os
import queue
import re
import secrets
import subprocess
import sys
import threading
import time
from collections import Counter
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Optional
from urllib.parse import parse_qs, parse_qsl, urlencode, urlparse

PROTOCOL = 1
KEY_VALID_DAYS = 7
LOGIN_TTL = KEY_VALID_DAYS * 24 * 3600
LOGIN_COOKIE = "rc_session"
LOGIN_MAX_FAILS = 5
LOGIN_BLOCK_SECONDS = 60
SSE_HEARTBEAT = 10
CLIENT_TTL = 60
OFFLINE_AFTER = 15
OFFLINE_RETAIN = 300
BODY_MAX = 64 * 1024 * 1024
READY_TIMEOUT = 12
LOCK_STALE = 60
LOCK_YOUNG = 5
INTERNAL_HEADER = "X-Baw-Hub"
HUB_PATHS = {"/api/auth", "/api/login", "/api/logout", "/api/instances", "/api/pending",
             "/api/events", "/api/subscriptions", "/api/hub/status"}
GLOBAL_EVENTS = {"instance", "turn_start", "turn_end", "status", "step", "confirm", "confirm_done",
                 "ask", "ask_done"}
_INSTANCE_RE = re.compile(r"^/api/i/([A-Za-z0-9_-]+)(/.*)?$")
_DROPPED = (ConnectionError, TimeoutError)


def log(fmt, *args) -> None:
    try:
        sys.stderr.write(time.strftime("[%H:%M:%S] ") + (fmt % args if args else fmt) + "\n")
        sys.stderr.flush()
    except Exception:
        pass


def pid_alive(pid) -> bool:
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        handle = kernel32.OpenProcess(0x1000, False, pid)
        if not handle:
            return ctypes.get_last_error() == 5
        try:
            code = wintypes.DWORD()
            ok = kernel32.GetExitCodeProcess(handle, ctypes.byref(code))
            return bool(ok) and code.value == 259
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def read_json(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def write_json(path: Path, data: dict) -> None:
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def key_valid(data) -> bool:
    try:
        return bool(data.get("key")) and datetime.fromisoformat(data["expires_at"]) > datetime.now()
    except (AttributeError, KeyError, TypeError, ValueError):
        return False


def new_key() -> dict:
    now = datetime.now()
    return {"key": secrets.token_urlsafe(24),
            "created_at": now.isoformat(timespec="seconds"),
            "expires_at": (now + timedelta(days=KEY_VALID_DAYS)).isoformat(timespec="seconds")}


def default_dir() -> Path:
    env = os.environ.get("BAWCODE_REMOTE_HUB_DIR")
    return Path(env) if env else Path.home() / ".bawcode" / "remote-hub"


def split_instance(path: str):
    match = _INSTANCE_RE.match(path)
    if not match:
        return None, path
    return match.group(1), "/api" + (match.group(2) or "")


class Hub:
    def __init__(self, root: Path, bind: str, port: int, idle: int, web: Path,
                 offline: int = OFFLINE_AFTER):
        self.root, self.bind, self.port, self.idle = root, bind, port, idle
        self.offline = offline
        self.page = web / "index.html"
        self.lock = threading.RLock()
        self.secret = secrets.token_urlsafe(24)
        self.instances: dict = {}
        self.browsers: dict = {}
        self.epoch = 0
        self.login_fails: list = []
        self.login_block_until = 0.0
        self.last_browser_seen = 0.0
        self.last_live = time.monotonic()
        self.stopping = threading.Event()
        self.httpd = None
        root.mkdir(parents=True, exist_ok=True)
        launch = read_json(root / "launch.json")
        try:
            (root / "launch.json").unlink()
        except OSError:
            pass
        if "password" in launch:
            self.set_password(str(launch.get("password") or ""))
        else:
            self.password = str(read_json(root / "auth.json").get("password") or "")
        self.key: dict = read_json(root / "key.json")
        if not key_valid(self.key):
            adopt = launch.get("adopt")
            self.key = new_key()
            if isinstance(adopt, dict) and key_valid(adopt):
                self.key = dict(adopt)
            write_json(root / "key.json", self.key)

    def key_expired(self) -> bool:
        return not key_valid(self.key)

    def set_password(self, password: str) -> None:
        with self.lock:
            self.password = password
            write_json(self.root / "auth.json", {"password": password})

    def browser_count(self) -> int:
        with self.lock:
            return len(self.browsers)

    def browser_online(self) -> bool:
        return bool(self.browsers) or (time.monotonic() - self.last_browser_seen) < CLIENT_TTL

    def viewers(self, iid: str) -> int:
        with self.lock:
            return sum(1 for b in self.browsers.values() if b["view"] == iid)

    def online_count(self) -> int:
        with self.lock:
            return sum(1 for i in self.instances.values() if i["online"])

    def single_instance(self):
        with self.lock:
            live = [iid for iid, i in self.instances.items() if i["online"]]
        return live[0] if len(live) == 1 else None

    def _offer(self, client: dict, raw: str) -> None:
        try:
            client["q"].put_nowait(raw)
        except queue.Full:
            pass

    def fan(self, iid: str, event: dict, raw=None) -> None:
        raw = raw or json.dumps({"i": iid, "e": event}, ensure_ascii=False)
        glob = event.get("t") in GLOBAL_EVENTS
        with self.lock:
            targets = [b for b in self.browsers.values() if glob or b["view"] == iid]
        for client in targets:
            self._offer(client, raw)

    def broadcast(self, event: dict) -> None:
        raw = json.dumps(event, ensure_ascii=False)
        with self.lock:
            targets = list(self.browsers.values())
        for client in targets:
            self._offer(client, raw)

    def add_browser(self, cid: str, client: dict) -> None:
        with self.lock:
            self.browsers[cid] = client
        threading.Thread(target=self.push_presence, daemon=True).start()

    def remove_browser(self, cid: str, client: dict) -> None:
        with self.lock:
            if self.browsers.get(cid) is client:
                del self.browsers[cid]
        threading.Thread(target=self.push_presence, daemon=True).start()

    def _start_pump(self, inst: dict) -> None:
        pump = inst.get("pump")
        if pump is None or not pump.is_alive():
            pump = threading.Thread(target=self.pump, args=(inst["id"],), daemon=True,
                                    name="hub-pump-" + inst["id"])
            inst["pump"] = pump
            pump.start()

    def register(self, data: dict) -> dict:
        iid = str(data.get("instance_id") or "")
        try:
            wport = int(data.get("port") or 0)
        except (TypeError, ValueError):
            wport = 0
        if not iid or not 0 < wport < 65536:
            return {"ok": False, "message": "instance_id 与 port 必填"}
        if "password" in data and str(data.get("password") or "") != self.password:
            log("实例 %s 的登录密码与协调中心不一致，沿用协调中心现值", iid)
        with self.lock:
            inst = self.instances.get(iid)
            if inst is None:
                inst = {"id": iid, "registered_at": time.time(), "offline_at": 0.0, "pump": None}
                self.instances[iid] = inst
            try:
                started = float(data.get("started_at") or 0)
            except (TypeError, ValueError):
                started = 0
            status = data.get("status")
            inst.update({
                "pid": int(data.get("pid") or 0), "port": wport,
                "name": str(data.get("name") or "BAWCode")[:80],
                "workspace": str(data.get("workspace") or ""),
                "started_at": started or time.time(),
                "hb": time.monotonic(), "online": True, "offline_at": 0.0,
                "status": dict(status) if isinstance(status, dict) else {},
            })
            self._start_pump(inst)
        self.fan(iid, {"t": "instance", "status": "online"})
        threading.Thread(target=self.push_presence, daemon=True).start()
        return {"ok": True, "protocol": PROTOCOL, "pid": os.getpid(), "port": self.port,
                "bind": self.bind, "secret": self.secret, "key": self.key}

    def heartbeat(self, data: dict) -> dict:
        iid = str(data.get("instance_id") or "")
        with self.lock:
            inst = self.instances.get(iid)
            if inst is None:
                return {"ok": False, "code": "not_registered", "message": "实例未注册"}
            inst["hb"] = time.monotonic()
            status = data.get("status")
            if isinstance(status, dict):
                inst["status"] = status
            revived = not inst["online"]
            inst["online"] = True
            inst["offline_at"] = 0.0
            if revived:
                self._start_pump(inst)
        if revived:
            self.fan(iid, {"t": "instance", "status": "online"})
        return {"ok": True, "online": self.browser_online(), "browsers": self.browser_count(),
                "viewers": self.viewers(iid), "key": self.key}

    def unregister(self, data: dict) -> dict:
        iid = str(data.get("instance_id") or "")
        with self.lock:
            existed = self.instances.pop(iid, None) is not None
        if existed:
            self.fan(iid, {"t": "instance", "status": "offline", "gone": True})
            threading.Thread(target=self.push_presence, daemon=True).start()
        return {"ok": True}

    def listing(self) -> dict:
        now = time.monotonic()
        with self.lock:
            live = Counter(i["name"] for i in self.instances.values() if i["online"])
            seen: Counter = Counter()
            items = []
            ordered = sorted(self.instances.values(), key=lambda i: (not i["online"], i["registered_at"]))
            for inst in ordered:
                st = inst["status"]
                name = inst["name"]
                if inst["online"]:
                    seen[name] += 1
                    if live[name] > 1 and seen[name] > 1:
                        name = f"{name} #{seen[name]}"
                items.append({
                    "id": inst["id"], "name": name, "workspace": inst["workspace"],
                    "pid": inst["pid"], "started_at": inst["started_at"], "online": inst["online"],
                    "offline_for": int(now - inst["hb"]) if not inst["online"] else 0,
                    "busy": bool(st.get("busy")),
                    "status": str(st.get("status") or ""), "phase": str(st.get("phase") or ""),
                    "model": str(st.get("model") or ""),
                    "mode": str(st.get("mode") or ""),
                    "mode_label": str(st.get("mode_label") or st.get("mode") or ""),
                    "session_title": str(st.get("session_title") or ""),
                    "pending": int(st.get("pending") or 0), "asks": int(st.get("asks") or 0),
                    "bee_active": bool(st.get("bee_active")),
                    "bee_escalations": int(st.get("bee_escalations") or 0),
                    "context_tokens": int(st.get("context_tokens") or 0),
                    "context_window": int(st.get("context_window") or 0),
                    "shared_workspace": [i["id"] for i in ordered
                                         if i is not inst and i["online"] and i["workspace"] == inst["workspace"]],
                })
            browsers = len(self.browsers)
        return {"ok": True, "hub": True, "protocol": PROTOCOL, "pid": os.getpid(),
                "port": self.port, "bind": self.bind, "instances": items, "browsers": browsers}

    def worker_call(self, iid: str, method: str, path: str, body=None, timeout: float = 3.0):
        with self.lock:
            inst = self.instances.get(iid)
            port = inst["port"] if inst is not None and inst["online"] else 0
        if not port:
            return None
        try:
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
        except (OSError, ValueError):
            return None
        try:
            payload = None if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers = {INTERNAL_HEADER: self.secret}
            if payload is not None:
                headers["Content-Type"] = "application/json"
            conn.request(method, path, body=payload, headers=headers)
            resp = conn.getresponse()
            raw = resp.read()
            try:
                data = json.loads(raw.decode("utf-8") or "{}")
            except ValueError:
                return None
            return data if isinstance(data, dict) else None
        except (OSError, http.client.HTTPException):
            return None
        finally:
            conn.close()

    def push_presence(self) -> None:
        online = self.browser_online()
        browsers = self.browser_count()
        with self.lock:
            targets = [(iid, self.viewers(iid)) for iid, inst in self.instances.items() if inst["online"]]
        for iid, viewers in targets:
            self.worker_call(iid, "POST", "/internal/presence",
                             {"online": online, "viewers": viewers, "browsers": browsers})

    def pending(self) -> dict:
        with self.lock:
            ids = [iid for iid, i in self.instances.items() if i["online"]]
        results: dict = {}

        def one(iid: str) -> None:
            results[iid] = (self.worker_call(iid, "GET", "/api/confirms"),
                            self.worker_call(iid, "GET", "/api/asks"))

        threads = [threading.Thread(target=one, args=(iid,), daemon=True) for iid in ids]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=8)
        names = {i["id"]: i["name"] for i in self.listing()["instances"]}
        out = {"ok": True, "pending": [], "asks": []}
        for iid in ids:
            confirms, asks = results.get(iid) or (None, None)
            for item in (confirms or {}).get("pending") or []:
                out["pending"].append({**item, "instance": iid, "instance_name": names.get(iid, iid)})
            for item in (asks or {}).get("asks") or []:
                out["asks"].append({**item, "instance": iid, "instance_name": names.get(iid, iid)})
        return out

    def _patch(self, iid: str, event: dict) -> None:
        delta = {"confirm": ("pending", 1), "confirm_done": ("pending", -1),
                 "ask": ("asks", 1), "ask_done": ("asks", -1)}.get(str(event.get("t")))
        with self.lock:
            inst = self.instances.get(iid)
            if inst is None:
                return
            status = inst["status"]
            if delta:
                status[delta[0]] = max(0, int(status.get(delta[0]) or 0) + delta[1])
            elif event.get("t") == "turn_start":
                status["busy"] = True
            elif event.get("t") == "turn_end":
                status["busy"] = False

    def pump(self, iid: str) -> None:
        backoff = 1.0
        first = True
        while not self.stopping.is_set():
            with self.lock:
                inst = self.instances.get(iid)
                if inst is None or not inst["online"]:
                    return
                port = inst["port"]
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=SSE_HEARTBEAT * 4)
            try:
                conn.request("GET", "/api/events", headers={INTERNAL_HEADER: self.secret})
                resp = conn.getresponse()
                if resp.status != 200:
                    raise OSError(f"实例事件流状态 {resp.status}")
                backoff = 1.0
                confirms = self.worker_call(iid, "GET", "/api/confirms") or {}
                asks = self.worker_call(iid, "GET", "/api/asks") or {}
                with self.lock:
                    inst = self.instances.get(iid)
                    if inst is not None:
                        inst["status"]["pending"] = len(confirms.get("pending") or [])
                        inst["status"]["asks"] = len(asks.get("asks") or [])
                if not first:
                    self.fan(iid, {"t": "reset"})
                first = False
                while not self.stopping.is_set():
                    line = resp.readline()
                    if not line:
                        break
                    if not line.startswith(b"data:"):
                        continue
                    try:
                        event = json.loads(line[5:].strip().decode("utf-8"))
                    except ValueError:
                        continue
                    if isinstance(event, dict) and event.get("t") not in (None, "hello"):
                        self._patch(iid, event)
                        self.fan(iid, event)
            except (OSError, http.client.HTTPException):
                pass
            finally:
                conn.close()
            if self.stopping.wait(backoff):
                return
            backoff = min(backoff * 2, 10.0)

    def maintain(self) -> None:
        while not self.stopping.wait(1.0):
            now = time.monotonic()
            try:
                with self.lock:
                    for iid, inst in list(self.instances.items()):
                        if inst["online"] and now - inst["hb"] > self.offline:
                            inst["online"] = False
                            inst["offline_at"] = time.time()
                            self.fan(iid, {"t": "instance", "status": "offline"})
                        elif not inst["online"] and time.time() - inst["offline_at"] > OFFLINE_RETAIN:
                            del self.instances[iid]
                    live = self.online_count() > 0
                    if live:
                        self.last_live = now
                if not live and now - self.last_live > self.idle:
                    log("在线实例已全部退出，协调中心空闲退出")
                    self.shutdown()
                    return
                owner = read_json(self.root / "hub.json")
                if int(owner.get("pid") or 0) != os.getpid():
                    if owner:
                        log("协调中心已被 pid=%s 取代，退出", owner.get("pid"))
                        self.shutdown()
                        return
                    write_json(self.root / "hub.json", self.info())
            except Exception as exc:
                log("维护循环异常: %r", exc)

    def info(self) -> dict:
        return {"pid": os.getpid(), "port": self.port, "bind": self.bind, "secret": self.secret,
                "started_at": time.time(), "protocol": PROTOCOL}

    def serve(self) -> None:
        self.httpd = _Server((self.bind, self.port), self)
        write_json(self.root / "hub.json", self.info())
        threading.Thread(target=self.maintain, daemon=True, name="hub-maintain").start()
        log("协调中心已启动 %s:%s pid=%s", self.bind, self.port, os.getpid())
        try:
            self.httpd.serve_forever(poll_interval=0.5)
        finally:
            self.stopping.set()
            owner = read_json(self.root / "hub.json")
            if int(owner.get("pid") or 0) == os.getpid():
                try:
                    (self.root / "hub.json").unlink()
                except OSError:
                    pass
            try:
                self.httpd.server_close()
            except OSError:
                pass
            log("协调中心已退出")

    def shutdown(self) -> None:
        self.stopping.set()
        if self.httpd is not None:
            threading.Thread(target=self.httpd.shutdown, daemon=True).start()

    def revoke(self) -> dict:
        with self.lock:
            self.key = new_key()
            self.epoch += 1
            write_json(self.root / "key.json", self.key)
        self.broadcast({"t": "kick"})
        return {"ok": True, "key": self.key}


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = sys.platform != "win32"

    def __init__(self, addr, hub: Hub):
        self.hub = hub
        super().__init__(addr, _Handler)

    def handle_error(self, request, client_address):
        exc = sys.exc_info()[1]
        if not isinstance(exc, _DROPPED):
            log("http 处理异常: %r", exc)


HUB: Optional[Hub] = None


def _hub() -> Hub:
    if HUB is None:
        raise RuntimeError("协调中心尚未初始化")
    return HUB


class _Handler(BaseHTTPRequestHandler):
    server_version = "BAWCodeHub"

    def log_message(self, fmt, *args):
        pass

    def _json(self, code, obj, extra_headers=None):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        try:
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            for k, v in (extra_headers or ()):
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)
        except _DROPPED:
            pass

    def _deny(self):
        self._json(403, {"ok": False, "message": "鉴权 token 无效或已过期"})

    def _body(self):
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            return None
        if length <= 0:
            return {}
        if length > BODY_MAX:
            return None
        try:
            data = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
        except (ValueError, OSError):
            return None
        return data if isinstance(data, dict) else None

    def _internal(self) -> bool:
        if self.client_address[0] not in ("127.0.0.1", "::1"):
            return False
        secret = _hub().secret
        given = self.headers.get(INTERNAL_HEADER) or ""
        return hmac.compare_digest(secret.encode("utf-8"), given.encode("utf-8"))

    def _make_login_token(self, expires: int) -> str:
        secret = str(_hub().key.get("key") or "").encode("utf-8")
        message = f"remote-login:{_hub().password}:{expires}".encode("utf-8")
        return f"{expires}.{hmac.new(secret, message, hashlib.sha256).hexdigest()}"

    def _login_token_valid(self, token: str) -> bool:
        if not _hub().password or _hub().key_expired():
            return False
        expires_text, separator, signature = token.partition(".")
        if not separator or not expires_text.isdigit() or len(signature) != 64:
            return False
        try:
            expires = int(expires_text)
        except ValueError:
            return False
        if expires <= int(time.time()):
            return False
        expected = self._make_login_token(expires)
        return hmac.compare_digest(expected.encode("ascii"), token.encode("utf-8"))

    def _check_auth(self) -> bool:
        params = parse_qs(urlparse(self.path).query)
        given = [value for name in ("key", "token") for value in params.get(name, [])]
        for part in self.headers.get("Cookie", "").split(";"):
            part = part.strip()
            if part.startswith(LOGIN_COOKIE + "="):
                given.append(part[len(LOGIN_COOKIE) + 1:])
                break
        real = str(_hub().key.get("key") or "")
        ok = _hub().key_expired() is False and any(value and (
            hmac.compare_digest(real.encode("utf-8"), value.encode("utf-8"))
            or self._login_token_valid(value)) for value in given)
        if ok:
            _hub().last_browser_seen = time.monotonic()
        return ok

    def _login(self):
        data = self._body()
        if data is None:
            self._json(400, {"ok": False, "message": "请求体不是合法 JSON"})
            return
        now = time.monotonic()
        with _hub().lock:
            if now < _hub().login_block_until:
                wait = int(_hub().login_block_until - now) + 1
                self._json(429, {"ok": False, "message": f"尝试次数过多，请 {wait} 秒后重试"})
                return
        password = _hub().password
        if not password:
            self._json(403, {"ok": False, "message": "尚未配置登录密码"})
            return
        given = str(data.get("password") or "")
        if not hmac.compare_digest(password.encode("utf-8"), given.encode("utf-8")):
            with _hub().lock:
                _hub().login_fails = [t for t in _hub().login_fails if now - t < LOGIN_BLOCK_SECONDS]
                _hub().login_fails.append(now)
                if len(_hub().login_fails) >= LOGIN_MAX_FAILS:
                    _hub().login_block_until = now + LOGIN_BLOCK_SECONDS
                    _hub().login_fails.clear()
            self._json(403, {"ok": False, "message": "密码错误"})
            return
        with _hub().lock:
            _hub().login_fails.clear()
            _hub().login_block_until = 0.0
        token = self._make_login_token(int(time.time()) + LOGIN_TTL)
        cookie = (f"{LOGIN_COOKIE}={token}; HttpOnly; Path=/; "
                  f"Max-Age={LOGIN_TTL}; SameSite=Lax")
        self._json(200, {"ok": True, "token": token}, extra_headers=[("Set-Cookie", cookie)])

    def _page(self):
        try:
            html = _hub().page.read_bytes()
        except OSError:
            self._json(500, {"ok": False, "message": "页面文件缺失"})
            return
        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(html)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(html)
        except _DROPPED:
            pass

    def _events(self, query: str):
        params = parse_qs(query)
        cid = (params.get("cid") or [""])[0] or secrets.token_hex(8)
        view = (params.get("view") or [""])[0] or None
        client = {"q": queue.Queue(maxsize=600), "view": None, "epoch": _hub().epoch}
        with _hub().lock:
            if view in _hub().instances:
                client["view"] = view
            _hub().browsers[cid] = client
        threading.Thread(target=_hub().push_presence, daemon=True).start()
        self.close_connection = True
        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            self.end_headers()
            hello = json.dumps({"t": "hello", "hub": True, "view": client["view"],
                                "expires_at": _hub().key.get("expires_at", "")}, ensure_ascii=False)
            self.wfile.write(f"data: {hello}\n\n".encode("utf-8"))
            self.wfile.flush()
            while not _hub().stopping.is_set():
                with _hub().lock:
                    mine = _hub().browsers.get(cid) is client
                if not mine:
                    break
                try:
                    raw = client["q"].get(timeout=SSE_HEARTBEAT)
                except queue.Empty:
                    raw = None
                if _hub().stopping.is_set():
                    break
                kick = raw is not None and raw.startswith('{"t": "kick"')
                if not kick and (client["epoch"] != _hub().epoch or _hub().key_expired()):
                    break
                try:
                    if raw is None:
                        self.wfile.write(b": ping\n\n")
                    else:
                        self.wfile.write(f"data: {raw}\n\n".encode("utf-8"))
                    self.wfile.flush()
                except _DROPPED:
                    break
                if kick:
                    break
        except _DROPPED:
            pass
        finally:
            _hub().remove_browser(cid, client)

    def _subscribe(self):
        data = self._body()
        cid = str((data or {}).get("cid") or "")
        target = str((data or {}).get("instance") or "")
        with _hub().lock:
            client = _hub().browsers.get(cid)
            if client is None:
                self._json(404, {"ok": False, "code": "no_subscription", "message": "事件连接不存在"})
                return
            client["view"] = target if target in _hub().instances else None
            view = client["view"]
        threading.Thread(target=_hub().push_presence, daemon=True).start()
        self._json(200, {"ok": True, "view": view})

    def _instance_target(self, path: str):
        iid, target = split_instance(path)
        if iid is None and path not in HUB_PATHS:
            iid = _hub().single_instance()
        return iid, target

    def _proxy(self, iid: str, target: str, query: str):
        with _hub().lock:
            inst = _hub().instances.get(iid)
            port = inst["port"] if inst is not None and inst["online"] else 0
            missing = inst is None
        if missing:
            self._json(404, {"ok": False, "code": "instance_not_found", "message": "实例不存在或已下线"})
            return
        if not port:
            self._json(410, {"ok": False, "code": "instance_offline", "message": "实例已离线"})
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length > BODY_MAX:
            self._json(413, {"ok": False, "message": "请求体超过大小上限"})
            return
        body = self.rfile.read(length) if length > 0 else None
        kept = [(k, v) for k, v in parse_qsl(query, keep_blank_values=True) if k not in ("key", "token")]
        url = target + ("?" + urlencode(kept) if kept else "")
        headers = {INTERNAL_HEADER: _hub().secret}
        if self.headers.get("Content-Type"):
            headers["Content-Type"] = self.headers["Content-Type"]
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=180)
        sent = False
        try:
            conn.request(self.command, url, body=body, headers=headers)
            resp = conn.getresponse()
            self.send_response(resp.status)
            for name in ("Content-Type", "Cache-Control"):
                value = resp.getheader(name)
                if value:
                    self.send_header(name, value)
            self.send_header("Connection", "close")
            self.end_headers()
            sent = True
            while True:
                chunk = resp.read(65536)
                if not chunk:
                    break
                self.wfile.write(chunk)
            self.wfile.flush()
        except _DROPPED:
            pass
        except (OSError, http.client.HTTPException):
            if not sent:
                self._json(502, {"ok": False, "code": "instance_unreachable", "message": "实例无响应"})
        finally:
            conn.close()
            self.close_connection = True

    def do_GET(self):
        try:
            self._get()
        except _DROPPED:
            pass
        except Exception as exc:
            if urlparse(getattr(self, "path", "")).path == "/api/events":
                raise
            log("GET 异常: %r", exc)
            try:
                self._json(500, {"ok": False, "message": f"服务器内部错误: {type(exc).__name__}"})
            except Exception:
                pass

    def _get(self):
        url = urlparse(self.path)
        path, query = url.path, url.query
        if path == "/favicon.ico":
            self._json(404, {"ok": False})
            return
        if path in ("/", "/index.html"):
            self._page()
            return
        if path.startswith("/internal/"):
            if not self._internal():
                self._json(403, {"ok": False, "message": "内部密钥无效"})
                return
            if path == "/internal/ping":
                self._json(200, {"ok": True, "pid": os.getpid(), "port": _hub().port, "bind": _hub().bind,
                                 "protocol": PROTOCOL, "key": _hub().key, "password": _hub().password,
                                 "instances": _hub().online_count()})
            elif path == "/internal/instances":
                self._json(200, _hub().listing())
            else:
                self._json(404, {"ok": False, "message": "not found"})
            return
        if path == "/api/auth":
            self._json(200, {"ok": True, "authed": self._check_auth(),
                             "password_required": bool(_hub().password), "hub": True,
                             "instances": _hub().online_count()})
            return
        if not self._check_auth():
            self._deny()
            return
        if path == "/api/instances":
            self._json(200, _hub().listing())
        elif path == "/api/hub/status":
            self._json(200, {"ok": True, "pid": os.getpid(), "port": _hub().port, "bind": _hub().bind,
                             "idle": _hub().idle, "instances": _hub().online_count(),
                             "browsers": _hub().browser_count(), "online": _hub().browser_online()})
        elif path == "/api/pending":
            self._json(200, _hub().pending())
        elif path == "/api/events":
            self._events(query)
        elif path == "/api/subscriptions":
            self._json(405, {"ok": False, "message": "请使用 POST"})
        else:
            iid, target = self._instance_target(path)
            if iid is None:
                self._json(404, {"ok": False, "code": "instance_required",
                                 "message": "没有唯一的在线实例，请指定目标实例（/api/i/<id>/...）"})
                return
            self._proxy(iid, target, query)

    def do_POST(self):
        try:
            self._post()
        except _DROPPED:
            pass
        except Exception as exc:
            log("POST 异常: %r", exc)
            try:
                self._json(500, {"ok": False, "message": f"服务器内部错误: {type(exc).__name__}"})
            except Exception:
                pass

    def _internal_post(self, path: str):
        data = self._body()
        if data is None:
            self._json(400, {"ok": False, "message": "请求体不是合法 JSON"})
            return
        if path == "/internal/register":
            self._json(200, _hub().register(data))
        elif path == "/internal/heartbeat":
            self._json(200, _hub().heartbeat(data))
        elif path == "/internal/unregister":
            self._json(200, _hub().unregister(data))
        elif path == "/internal/revoke":
            self._json(200, _hub().revoke())
        elif path == "/internal/config":
            _hub().set_password(str(data.get("login_password") or ""))
            self._json(200, {"ok": True})
        else:
            self._json(404, {"ok": False, "message": "not found"})

    def _post(self):
        url = urlparse(self.path)
        path, query = url.path, url.query
        if path == "/api/login":
            self._login()
            return
        if path == "/api/logout":
            cookie = f"{LOGIN_COOKIE}=; HttpOnly; Path=/; Max-Age=0; SameSite=Lax"
            self._json(200, {"ok": True}, extra_headers=[("Set-Cookie", cookie)])
            return
        if path.startswith("/internal/"):
            if not self._internal():
                self._json(403, {"ok": False, "message": "内部密钥无效"})
                return
            self._internal_post(path)
            return
        if not self._check_auth():
            self._deny()
            return
        if path == "/api/subscriptions":
            self._subscribe()
            return
        iid, target = self._instance_target(path)
        if iid is None:
            self._json(404, {"ok": False, "code": "instance_required",
                             "message": "没有唯一的在线实例，请指定目标实例（/api/i/<id>/...）"})
            return
        self._proxy(iid, target, query)


def call(port: int, method: str, path: str, secret: str, body=None, timeout: float = 3.0):
    try:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    except (OSError, ValueError):
        return 0, {}
    try:
        payload = None if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers = {INTERNAL_HEADER: secret}
        if payload is not None:
            headers["Content-Type"] = "application/json"
        conn.request(method, path, body=payload, headers=headers)
        resp = conn.getresponse()
        raw = resp.read()
        try:
            data = json.loads(raw.decode("utf-8") or "{}")
        except ValueError:
            data = {}
        return resp.status, data if isinstance(data, dict) else {}
    except (OSError, http.client.HTTPException):
        return 0, {}
    finally:
        conn.close()


def probe(root: Path):
    info = read_json(root / "hub.json")
    try:
        port, pid = int(info.get("port") or 0), int(info.get("pid") or 0)
    except (TypeError, ValueError):
        return None
    secret = str(info.get("secret") or "")
    if not 0 < port < 65536 or not secret or not pid_alive(pid):
        return None
    code, data = call(port, "GET", "/internal/ping", secret, timeout=1.5)
    if code != 200 or not data.get("ok") or int(data.get("pid") or 0) != pid:
        return None
    key = data.get("key")
    return {"port": port, "pid": pid, "secret": secret, "bind": str(data.get("bind") or ""),
            "key": key if isinstance(key, dict) else {}, "password": str(data.get("password") or "")}


def _lock_path(root: Path) -> Path:
    return root / "hub.lock"


def _try_lock(root: Path) -> bool:
    path = _lock_path(root)
    for _ in range(2):
        try:
            fd = os.open(str(path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            try:
                age = time.time() - path.stat().st_mtime
            except OSError:
                continue
            holder = read_json(path)
            if age < LOCK_YOUNG or (age < LOCK_STALE and pid_alive(holder.get("pid"))):
                return False
            try:
                path.unlink()
            except OSError:
                return False
        except OSError:
            return False
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(json.dumps({"pid": os.getpid(), "t": time.time()}))
        return True
    return False


def _unlock(root: Path) -> None:
    try:
        _lock_path(root).unlink()
    except OSError:
        pass


def _await(root: Path, timeout: float):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        found = probe(root)
        if found:
            return found
        time.sleep(0.25)
    return probe(root)


def _spawn(root: Path, port: int, bind: str, idle: int, adopt, password: str, web: Path) -> bool:
    write_json(root / "launch.json", {"port": port, "bind": bind, "idle": idle,
                                      "adopt": adopt if isinstance(adopt, dict) else None,
                                      "password": password})
    cmd = [sys.executable, str(Path(__file__).resolve().with_name("hub.py")),
           "--dir", str(root), "--port", str(port), "--bind", bind,
           "--idle", str(idle), "--web", str(web)]
    log_path = root / "hub.log"
    out, handle = subprocess.DEVNULL, None
    try:
        if log_path.exists() and log_path.stat().st_size > 512 * 1024:
            log_path.unlink()
        handle = open(log_path, "ab")
        out = handle
    except OSError:
        pass
    try:
        if sys.platform != "win32":
            subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT,
                             start_new_session=True, close_fds=True)
            return True
        base = 0x200 | 0x08000000
        for extra in (0x01000000, 0):
            try:
                subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT,
                                 creationflags=base | extra, close_fds=True)
                return True
            except OSError:
                if not extra:
                    return False
        return False
    except OSError:
        return False
    finally:
        if handle is not None:
            handle.close()


def ensure(root: Path, port: int, bind: str, idle: int, adopt, password: str, web: Path):
    root.mkdir(parents=True, exist_ok=True)
    found = probe(root)
    if found:
        return found
    deadline = time.monotonic() + READY_TIMEOUT * 2
    while time.monotonic() < deadline:
        if _try_lock(root):
            try:
                found = probe(root)
                if found:
                    return found
                _spawn(root, port, bind, idle, adopt, password, web)
                return _await(root, READY_TIMEOUT)
            finally:
                _unlock(root)
        found = _await(root, 3.0)
        if found:
            return found
    return None


def register(info: dict, meta: dict):
    return call(info["port"], "POST", "/internal/register", info["secret"], meta, timeout=5.0)


def heartbeat(info: dict, iid: str, status: dict):
    return call(info["port"], "POST", "/internal/heartbeat", info["secret"],
                {"instance_id": iid, "status": status})


def unregister(info: dict, iid: str):
    return call(info["port"], "POST", "/internal/unregister", info["secret"],
                {"instance_id": iid}, timeout=2.0)


def revoke(info: dict):
    return call(info["port"], "POST", "/internal/revoke", info["secret"], {}, timeout=5.0)


def instances(info: dict):
    return call(info["port"], "GET", "/internal/instances", info["secret"], timeout=3.0)


def set_password(info: dict, password: str):
    return call(info["port"], "POST", "/internal/config", info["secret"],
                {"login_password": password}, timeout=3.0)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="BAWCode 远程控制协调中心")
    parser.add_argument("--dir", required=True)
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--bind", default="0.0.0.0")
    parser.add_argument("--idle", type=int, default=60)
    parser.add_argument("--offline", type=int, default=OFFLINE_AFTER)
    parser.add_argument("--web", required=True)
    args = parser.parse_args(argv)
    if not 0 < args.port < 65536:
        log("端口非法: %s", args.port)
        return 2
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except OSError:
                pass
    global HUB
    HUB = Hub(Path(args.dir), args.bind, args.port, args.idle, Path(args.web), args.offline)
    HUB.serve()
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except OSError as exc:
        log("协调中心启动失败: %r", exc)
        sys.exit(2)
