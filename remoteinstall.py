"""Remote package install with flatz's Remote Package Installer (RPI).

RPI runs on the console (HTTP on port 12800). We ask it to install
"http://<this PC>:<port>/<token>/<name>.pkg"; the console then downloads
the package from a small file server here and installs it.

The file server is the only part of the dashboard that listens on the LAN,
so it is deliberately narrow:
  * it serves only packages you asked to install, each under a random token;
  * it answers only the console's IP address;
  * GET/HEAD only, with byte ranges (the console downloads in parts);
  * it stops when nothing is shared, and shares expire after 6 idle hours.
"""
import ipaddress
import json
import os
import re
import secrets
import socket
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import quote, unquote

from flask import Blueprint, jsonify, request

import features as F

bp = Blueprint("remoteinstall", __name__)
C = F.C

RPI_PORT = 12800
SHARE_IDLE = 6 * 3600
SHARES = {}            # token -> {"path", "name", "size", "last", "sent", "host"}
TASKS = {}             # our id -> {"name", "token", "started", "host", "tid"} (tid: the console's own number)
_lock = threading.Lock()
_server = {"srv": None, "thread": None, "ip": None, "port": None}
_next_id = iter(range(1, 1 << 62))


def add_task(host, tid, info):
    """Record an install. Each console numbers its own tasks (two PS4s can both
    say "task 1"), so the page gets our own id, mapped to (console, its number)."""
    key = next(_next_id)
    TASKS[key] = {**info, "host": host, "tid": tid}
    return key


# ----------------------------------------------------------------- RPI client
def rpi_json(text):
    """RPI prints numbers as bare hex (`"length": 0x1A2B`), which isn't JSON."""
    fixed = re.sub(r'(:\s*)(-?)0x([0-9a-fA-F]+)', lambda m: f"{m[1]}{m[2]}{int(m[3], 16)}", text)
    return json.loads(fixed)


def rpi_call(ip, path, body, timeout=10):
    req = urllib.request.Request(f"http://{ip}:{RPI_PORT}{path}", json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            text = r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        text = e.read().decode("utf-8", "replace")
    try:
        return rpi_json(text)
    except ValueError:
        raise RuntimeError(f"unexpected reply from the installer: {text[:120]!r}")


def rpi_error(d):
    if d.get("error"):
        return str(d["error"])
    if d.get("error_code") is not None:
        return f"error code 0x{int(d['error_code']) & 0xFFFFFFFF:08X}"
    return "the installer refused"


# ----------------------------------------------------------------- file server
class _Handler(BaseHTTPRequestHandler):
    server_version = "PSHD"
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):          # keep the dashboard window quiet
        pass

    def _share(self):
        parts = self.path.split("?", 1)[0].lstrip("/").split("/", 1)
        with _lock:
            s = SHARES.get(parts[0]) if len(parts) == 2 else None
            if s and s.get("host") and self.client_address[0] != s["host"]:
                s = False                     # each file is served only to the console installing it
            elif s:
                s["last"] = time.time()
        if s is False:
            self.send_error(403)
            return None
        if not s or unquote(parts[1]) != s["name"]:
            self.send_error(404)
            return None
        return s

    def _range(self, size):
        h = self.headers.get("Range", "")
        m = re.fullmatch(r"bytes=(\d*)-(\d*)", h.strip())
        if not m or (m[1] == "" and m[2] == ""):
            return 0, size - 1, False
        if m[1] == "":                     # last N bytes
            n = int(m[2])
            if n == 0:
                return None
            return max(0, size - n), size - 1, True
        start, end = int(m[1]), int(m[2]) if m[2] else size - 1
        if start >= size or end < start:
            return None
        return start, min(end, size - 1), True

    def do_HEAD(self):
        self._serve(head=True)

    def do_GET(self):
        self._serve(head=False)

    def _serve(self, head):
        s = self._share()
        if not s:
            return
        size = s["size"]
        rng = self._range(size)
        if rng is None:
            self.send_response(416)
            self.send_header("Content-Range", f"bytes */{size}")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        start, end, partial = rng
        self.send_response(206 if partial else 200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(end - start + 1))
        if partial:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.end_headers()
        if head:
            return
        try:
            with open(s["path"], "rb") as f:
                f.seek(start)
                left = end - start + 1
                while left > 0:
                    chunk = f.read(min(1 << 20, left))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    left -= len(chunk)
                    with _lock:
                        s["sent"] += len(chunk)
                        s["last"] = time.time()
        except (ConnectionError, OSError):
            pass                            # the console closed the connection (normal for ranges)


def _lan_ip_towards(console_ip):
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect((console_ip, 1))         # no packet is sent; picks the interface that reaches it
        return s.getsockname()[0]
    finally:
        s.close()


def _ensure_server(console_ip):
    ip = _lan_ip_towards(console_ip)
    if _server["srv"] and _server["ip"] == ip:
        return ip, _server["port"]
    now = time.time()
    # only a download that's really going on counts (fetched in the last 5 min, not all sent):
    # an install whose page was closed must not block other consoles for hours
    if _server["srv"] and any(s.get("host") != console_ip and now - s["last"] < 300 and s["sent"] < s["size"]
                              for s in SHARES.values()):
        # moving the server to another network card would cut off that console's download
        raise OSError("an install to another console is still being served from this PC; "
                      "let it finish (or cancel it) first")
    _stop_server()
    srv = ThreadingHTTPServer((ip, 0), _Handler)
    srv.daemon_threads = True
    _server.update(srv=srv, ip=ip, port=srv.server_address[1],
                   thread=threading.Thread(target=srv.serve_forever, name="pkg-server", daemon=True))
    _server["thread"].start()
    return ip, _server["port"]


def _stop_server():
    srv = _server["srv"]
    if srv:
        _server.update(srv=None, thread=None, ip=None, port=None)
        threading.Thread(target=srv.shutdown, daemon=True).start()


def _expire():
    now = time.time()
    with _lock:          # decide and stop in one step, so a new share can't slip in between
        for t in [t for t, s in SHARES.items() if now - s["last"] > SHARE_IDLE]:
            SHARES.pop(t, None)
        if not SHARES:
            _stop_server()


# ----------------------------------------------------------------- endpoints
def _console():
    c = C.tgt_cfg("ps4")
    ipaddress.ip_address(c["ip"])
    return c["ip"]


@bp.get("/api/rpi/status")
def api_rpi_status():
    _expire()
    ip = _console()
    up = C.probe_port(ip, RPI_PORT)
    with _lock:
        shares = [{"name": s["name"], "size": s["size"], "sent": s["sent"]} for s in SHARES.values()]
    return jsonify({"ok": True, "available": bool(up), "port": RPI_PORT, "serving": bool(_server["srv"]),
                    "shares": shares})


@bp.post("/api/rpi/install")
def api_rpi_install():
    data = request.get_json(force=True, silent=True) or {}
    path = str(data.get("path", "")).strip().strip('"')
    if not path.lower().endswith(".pkg") or not os.path.isfile(path):
        return F.err("pick a .pkg file on this PC")
    with open(path, "rb") as f:
        if f.read(4) != b"\x7fCNT":
            return F.err("that file isn't a PS4 package")
    try:
        console = _console()
    except ValueError:
        return F.err("set the PS4's IP in Settings first")
    if not C.probe_port(console, RPI_PORT):
        return F.err("Remote Package Installer isn't running on the PS4 (port 12800). Start it on the console first.", 502)
    name = os.path.basename(path)
    token = secrets.token_urlsafe(16)
    with _lock:      # share first, so the server can't be stopped as "idle" while it starts
        SHARES[token] = {"path": path, "name": name, "size": os.path.getsize(path), "last": time.time(), "sent": 0,
                         "host": console}
    try:
        with _lock:
            ip, port = _ensure_server(console)
    except OSError as e:
        with _lock:
            SHARES.pop(token, None)
        return F.err(f"couldn't start the file server for the console: {e}", 500)
    url = f"http://{ip}:{port}/{token}/{quote(name)}"
    try:
        d = rpi_call(console, "/api/install", {"type": "direct", "packages": [url]}, timeout=30)
    except Exception as e:
        with _lock:
            SHARES.pop(token, None)
        return F.err(f"couldn't reach the installer: {e}", 502)
    if d.get("status") != "success":
        with _lock:
            SHARES.pop(token, None)
        return F.err(f"the installer said: {rpi_error(d)}", 502)
    tid = int(d.get("task_id", -1))
    # progress/cancel always ask this console, even after a switch
    key = add_task(console, tid, {"name": name, "token": token, "started": time.time(), "title": d.get("title", "")})
    F.log_event("package", f"remote install started: {name} (task {tid})")
    return jsonify({"ok": True, "task_id": key, "title": d.get("title", ""), "name": name})


@bp.get("/api/rpi/progress")
def api_rpi_progress():
    try:
        tid = int(request.args.get("task_id", ""))
    except ValueError:
        return F.err("bad task id")
    t = TASKS.get(tid)
    if t is None:                                  # e.g. the dashboard restarted mid-install
        return F.err("this install isn't known to the dashboard any more; check the PS4's notifications", 404)
    problem = None
    try:
        d = rpi_call(t.get("host") or _console(), "/api/get_task_progress", {"task_id": t.get("tid", tid)})
        if d.get("status") != "success":
            problem = f"the installer said: {rpi_error(d)}"
    except Exception as e:
        problem = f"couldn't reach the installer: {e}"
    if problem:
        last = t.get("last") or {}
        if last.get("total") and last.get("done", 0) >= last["total"]:
            # all data was transferred and the task is gone now: it finished
            d = {"length_total": last["total"], "transferred_total": last["total"], "error": 0}
        else:
            t["fails"] = t.get("fails", 0) + 1
            if t["fails"] < 3:                    # busy installing: try again
                return jsonify({"ok": False, "retry": True, "error": problem})
            with _lock:                           # give up: stop serving the file
                SHARES.pop(t.get("token"), None)
            _expire()
            return F.err(problem, 502)
    t["fails"] = 0
    total = int(d.get("length_total") or d.get("length") or 0)
    got = int(d.get("transferred_total") or d.get("transferred") or 0)
    t["last"] = {"total": total, "done": got}
    err_code = int(d.get("error") or 0)
    finished = total > 0 and got >= total and not err_code
    if finished or err_code:
        with _lock:
            SHARES.pop(t.get("token"), None)
        if t and not t.get("logged"):
            t["logged"] = True
            F.log_event("package", f"remote install of {t.get('name')} "
                                   + ("finished" if finished else f"failed (error 0x{err_code & 0xFFFFFFFF:08X})"),
                        ok=not err_code)
            F.notify_user("Install finished" if finished else "Install failed",
                          f"{t.get('name')}" + ("" if finished else f" (error 0x{err_code & 0xFFFFFFFF:08X})"))
        _expire()
    return jsonify({"ok": True, "task_id": tid, "name": t.get("name", ""), "total": total, "done": got,
                    "rest_sec": int(d.get("rest_sec_total") or d.get("rest_sec") or 0),
                    "preparing": int(d.get("preparing_percent") or 0), "finished": finished,
                    "error": f"0x{err_code & 0xFFFFFFFF:08X}" if err_code else ""})


@bp.post("/api/rpi/cancel")
def api_rpi_cancel():
    data = request.get_json(force=True, silent=True) or {}
    try:
        tid = int(data.get("task_id"))
    except (TypeError, ValueError):
        return F.err("bad task id")
    t = TASKS.get(tid)
    if t is None:                 # never guess: the same number may be another install on another console
        return F.err("this install isn't known to the dashboard any more; stop it on the console", 404)
    try:
        d = rpi_call(t.get("host") or _console(), "/api/stop_task", {"task_id": t.get("tid", tid)})
    except Exception as e:
        return F.err(f"couldn't reach the installer: {e}", 502)
    with _lock:
        SHARES.pop(t.get("token"), None)
    _expire()
    return jsonify({"ok": d.get("status") == "success", "error": "" if d.get("status") == "success" else rpi_error(d)})


def init(app):
    app.register_blueprint(bp)
