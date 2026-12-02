#!/usr/bin/env python3
"""
PS Homebrew Dashboard - a local control panel for your own jailbroken PS4 / PS5.

Runs on your PC, serves a web UI, and talks to the consoles over your LAN using
standard homebrew services that are already running on a jailbroken console:

    - Payload / ELF loader port (TCP)      send a .bin/.elf to the running loader
    - FTP server (etaHEN / GoldHEN FTP)    browse / transfer / manage files
    - PS4Debug (port 744, PS4 only)        process list, kernel base, memory, reboot

Nothing here is an exploit or a jailbreak: the console must already be jailbroken
with its homebrew services running. This is a management console, like an FTP
client or a payload sender, for hardware you own.

Run:
    pip install -r requirements.txt
    python app.py
    # then open http://127.0.0.1:8777
"""
import io
import sys
import ipaddress
import re
import threading
import concurrent.futures
import base64
import json
import time
import socket
import asyncio
import ftplib
import os.path
from pathlib import Path

from flask import Flask, request, jsonify, render_template, send_file, abort, redirect

import access
import features
import lifetime

try:
    import ps4debug
except Exception:  # pragma: no cover
    ps4debug = None


class _DebugHub:
    """One background event loop that runs every PS4Debug call.

    PS4Debug on the console serves one client at a time and connecting is slow
    (~1 s), so all requests share ONE persistent connection, used one command
    block at a time (see the patched get_socket below). Requests from Flask
    threads are handed to this loop with run_coroutine_threadsafe.
    """

    def __init__(self):
        self.loop = asyncio.new_event_loop()
        threading.Thread(target=self.loop.run_forever, name="ps4debug-hub", daemon=True).start()

    def run(self, coro, timeout=8):
        fut = asyncio.run_coroutine_threadsafe(asyncio.wait_for(coro, timeout), self.loop)
        try:
            return fut.result(timeout + 2)
        except concurrent.futures.TimeoutError:
            fut.cancel()
            raise TimeoutError("PS4Debug did not answer in time")


HUB = _DebugHub()
_CONNS = {}      # (host, port) -> (reader, writer), lives on the hub loop
_LOCKS = {}      # (host, port) -> asyncio.Lock
_OWNERS = {}     # (host, port) -> task holding the lock (makes it re-entrant)


def drop_conns(host):
    """Close the shared PS4Debug connection(s) to a console we stop using
    (e.g. after switching saved consoles), so its single client slot is free.
    Waits for a command in progress to finish first."""
    async def go():
        # every lock, not just open connections: one may be opening right now
        for key in [k for k in list(_LOCKS) if k[0] == host]:
            lock = _LOCKS.setdefault(key, asyncio.Lock())
            async with lock:
                conn = _CONNS.pop(key, None)
                if conn:
                    conn[1].close()
    try:
        HUB.run(go(), 10)
    except Exception:
        pass


RETIRED = set()          # consoles we switched away from: no new PS4Debug connections to them
CONSOLE_HOOKS = []       # called as hook(old_ip, new_ip) when the PS4's address changes


def console_changed(old_ip, new_ip):
    """The PS4 setting now points at another console (Settings, first-run
    setup or a saved console). Everything tied to the old one stops: hooks
    clear frozen values and memory searches, the old console is retired so a
    running scan can't reconnect to it, and its PS4Debug slot is freed."""
    if not old_ip or old_ip == new_ip:
        return
    with CONFIG_LOCK:
        # two switches at once may get here in either order: go by what's saved
        # now, so the console in use is never retired and no other one escapes
        try:
            cur = load_config()["ps4"].get("ip")
        except Exception:                 # config.json briefly locked: the caller just saved new_ip
            cur = new_ip
        if old_ip != cur:
            RETIRED.add(old_ip)
        RETIRED.discard(cur)
    for hook in list(CONSOLE_HOOKS):
        try:
            hook(old_ip, new_ip)
        except Exception:
            pass
    drop_conns(old_ip)


def _patch_ps4debug_pool():
    """Share one persistent PS4Debug connection instead of the library's pool.

    The library pools sockets per client object, but this app makes a client
    per request, so sockets were never reused or closed; they piled up until
    PS4Debug stopped answering. Now every get_socket() block takes a lock on a
    single shared connection. If a command fails or is cancelled midway, the
    connection is dropped (the stream may be out of sync) and reopened on the
    next call.
    """
    import contextlib
    pool_cls = getattr(ps4debug, "SocketPool", None)
    if pool_cls is None:
        return

    @contextlib.asynccontextmanager
    async def get_socket(self):
        key = (self.host, self.port)
        me = asyncio.current_task()
        if _OWNERS.get(key) is me:            # nested use inside the same command block
            yield _CONNS[key]
            return
        if self.host in RETIRED:
            raise ConnectionError("you switched to another console; this one is no longer used")
        lock = _LOCKS.setdefault(key, asyncio.Lock())
        async with lock:
            if self.host in RETIRED:              # retired while we waited for the lock
                raise ConnectionError("you switched to another console; this one is no longer used")
            _OWNERS[key] = me
            try:
                conn = _CONNS.get(key)
                # the console closing its end (payload reloaded/crashed) leaves the
                # Windows transport half-open, so check the reader side too
                if conn is not None and (conn[1].is_closing() or conn[0].at_eof()
                                         or conn[0].exception() is not None):
                    _CONNS.pop(key, None)
                    conn[1].close()
                    conn = None
                if conn is None:
                    conn = await asyncio.wait_for(asyncio.open_connection(*key), 5)
                    _CONNS[key] = conn
                try:
                    yield conn
                except BaseException:
                    _CONNS.pop(key, None)
                    conn[1].close()
                    raise
            finally:
                _OWNERS.pop(key, None)
                if self.host in RETIRED:          # switched away meanwhile: free its only client slot
                    old = _CONNS.pop(key, None)
                    if old:
                        old[1].close()

    pool_cls.get_socket = get_socket
    pool_cls.__del__ = lambda self: None


if ps4debug is not None:
    _patch_ps4debug_pool()

# APP_DIR: the program's own files (templates, static, tools.json). Inside the
# Windows .exe these are unpacked to a temp folder (sys._MEIPASS), read-only.
# HOME_DIR: where settings and data live (config.json, data/). Next to the .exe
# when packaged, next to app.py otherwise; PSHD_HOME overrides it (used by tests).
APP_DIR = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
HOME_DIR = Path(os.environ.get("PSHD_HOME")
                or (Path(sys.executable).resolve().parent if getattr(sys, "frozen", False) else APP_DIR))
HOME_DIR.mkdir(parents=True, exist_ok=True)
CONFIG_PATH = HOME_DIR / "config.json"

VERSION = "1.4.1"                              # must match the release tag (checked in CI)
REPO = "hiya1985/ps-homebrew-dashboard"        # where the update check looks for releases

DEFAULT_CONFIG = {
    "app": {
        "setup_done": False,     # first-run setup shown until this is true
        "check_updates": True,   # ask GitHub for a newer release (once every few hours)
        "theme": "auto",         # auto / dark / light
        "lan_access": False,     # phone access: also listen on the home network (restart needed)
        "keep_running": False,   # keep running after the page is closed (auto-send, automatic backups)
        "notifications": True,   # Windows notifications when background jobs finish
        "store_source": "",      # homebrew catalog address ("" = the default store)
    },
    "ps4": {
        "ip": "192.168.1.100",  # set your console's IP in Settings
        "ftp_port": 2121,       # GoldHEN FTP (etaHEN uses 1337)
        "payload_port": 9090,   # GoldHEN binloader (etaHEN uses 9020/9021)
        "ps4debug_port": 744,
        "firmware": "",          # e.g. "9.00" -- used to check package requirements
        "pkg_dirs": [],          # folders on this PC to list .pkg files from
        "auto_send": False,      # send auto-send payload favourites when the PS4 boots
    },
    "ps5": {
        "ip": "192.168.1.101",
        "ftp_port": 1337,
        "payload_port": 9021,   # ps5 elf loader (etaHEN / ps5-payload-elfldr)
        "debug_port": 0,        # set if you run a ps5 debug server; 0 = disabled
    },
}

app = Flask(__name__, template_folder=str(APP_DIR / "templates"), static_folder=str(APP_DIR / "static"))


# ----------------------------- safe JSON files -------------------------------
def atomic_write_json(path, obj, indent=1):
    """Write JSON so the file is always either the old or the new version:
    write a temp file, flush it to disk, then swap it in. A crash or a reader
    in the middle never sees an empty or half-written file."""
    path = Path(path)
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, indent=indent)
        f.flush()
        os.fsync(f.fileno())
    for attempt in range(20):        # Windows refuses the swap while another process
        try:                         # (antivirus, OneDrive) briefly has the file open
            os.replace(tmp, path)
            return
        except PermissionError:
            if attempt == 19:
                raise
            time.sleep(0.05)


def read_json(path, default, expect=None):
    """Read a JSON file. A missing file gives `default`. A damaged one is kept as
    <name>.bad-<time> (so nothing is lost silently) and `default` is returned."""
    path = Path(path)
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return default
    except PermissionError:          # locked for a moment: try once more
        time.sleep(0.1)
        text = path.read_text(encoding="utf-8")
    try:
        data = json.loads(text)
        if expect is not None and not isinstance(data, expect):
            raise ValueError(f"expected {expect.__name__}")
        return data
    except ValueError:
        bad = path.with_name(f"{path.name}.bad-{time.strftime('%Y%m%d-%H%M%S')}")
        try:
            os.replace(path, bad)
            print(f"[warning] {path.name} was damaged; kept a copy as {bad.name}")
        except OSError:
            pass
        return default


# ----------------------------- config ---------------------------------------
CONFIG_LOCK = threading.RLock()


def load_config():
    with CONFIG_LOCK:
        cfg = read_json(CONFIG_PATH, None, expect=dict)
        if cfg is None:              # first run (or a damaged file, kept as .bad)
            cfg = json.loads(json.dumps(DEFAULT_CONFIG))
            save_config(cfg)
            return cfg
        if "app" not in cfg:
            # config from before first-run setup existed: already set up
            cfg["app"] = {"setup_done": True}
        # merge in any missing default keys
        for tgt, defaults in DEFAULT_CONFIG.items():
            if not isinstance(cfg.get(tgt), dict):
                cfg[tgt] = {}
            for k, v in defaults.items():
                cfg[tgt].setdefault(k, v)
        return cfg


def save_config(cfg):
    with CONFIG_LOCK:
        atomic_write_json(CONFIG_PATH, cfg, indent=2)


def tgt_cfg(target):
    cfg = load_config()
    if target not in cfg:
        raise ValueError(f"unknown target: {target}")
    return cfg[target]


# ----------------------------- helpers ---------------------------------------
def probe_port(ip, port, timeout=1.5):
    if not port:
        return False
    try:
        with socket.create_connection((ip, int(port)), timeout=timeout):
            return True
    except OSError:
        return False


def probe_ftp(ip, port, timeout=2.5):
    """Gentle FTP liveness check: read the 220 banner, send QUIT, close cleanly.

    A bare connect+close leaves GoldHEN's FTP worker thread hung (it wedges the
    service after a few probes), so we complete a proper minimal FTP exchange and
    let the server reap the connection itself.
    """
    if not port:
        return False
    try:
        with socket.create_connection((ip, int(port)), timeout=timeout) as s:
            s.settimeout(timeout)
            banner = s.recv(128)
            if not banner.startswith(b"220"):
                return False          # accepted socket but not a healthy FTP server
            try:
                s.sendall(b"QUIT\r\n")
                s.recv(128)
            except OSError:
                pass                  # QUIT best-effort; banner already proved it live
            return True
    except OSError:
        return False


def ftp_connect(c):
    ftp = ftplib.FTP()
    try:
        ftp.connect(c["ip"], int(c["ftp_port"]), timeout=8)
        ftp.login()  # anonymous; PS4/PS5 homebrew FTP needs no auth
    except BaseException as e:
        try:
            ftp.close()           # never leak a slot on GoldHEN's small FTP server
        except Exception:
            pass
        if not isinstance(e, EOFError):
            raise
        raise RuntimeError(
            "server accepted the connection but sent no FTP banner. The GoldHEN "
            "FTP service is likely wedged / out of connection slots -- toggle FTP "
            "off and on in GoldHEN (or reboot the console) and try again.")
    return ftp


def run_async(coro, timeout=8):
    """Run a PS4Debug coroutine on the shared hub loop and wait for it."""
    return HUB.run(coro, timeout)


def err(msg, code=400):
    return jsonify({"ok": False, "error": str(msg)}), code


def ps4dbg_err(e):
    """Turn PS4Debug connection failures into an actionable message."""
    if isinstance(e, ConnectionRefusedError) or getattr(e, "winerror", None) in (1225, 10061):
        return err("PS4Debug refused the connection (port 744). Load the PS4Debug "
                   "payload on the console (GoldHEN plugin or Payload sender) and retry.", 502)
    if isinstance(e, (TimeoutError, asyncio.TimeoutError)) or getattr(e, "winerror", None) in (10060, 121):
        return err("PS4Debug timed out. Check the PS4 IP in Settings and that the console is on.", 504)
    if isinstance(e, OSError) and getattr(e, "winerror", None) in (10065, 10051, 1231):
        return err("PS4 is unreachable on the network. Check the IP in Settings.", 504)
    return err(f"PS4Debug error: {e}", 502)


# ----------------------------- request guard ---------------------------------
# The dashboard only listens on localhost, but a web page open in any browser
# tab could still POST to it (CSRF) or reach it through DNS rebinding. Accept
# only requests addressed to our own host and coming from our own page.
PORT = 8777
ALLOWED_HOSTS = {f"127.0.0.1:{PORT}", f"localhost:{PORT}"}
ACCESS = access.Access(PORT, HOME_DIR / "data" / "sessions.json", read_json, atomic_write_json)
PAIR_OPEN = ("/pair", "/api/pair")              # the only things an unpaired device may load
LOCAL_ONLY = ("/api/access", "/api/update/install")   # phone access and self-update: from this PC only


@app.before_request
def _count_request():
    """Track requests in progress so the dashboard never stops mid-transfer."""
    from flask import g
    g.lifetime_rid = object()
    lifetime.request_started(g.lifetime_rid, request.path)
    g.lifetime_counted = True


@app.teardown_request
def _uncount_request(exc):
    from flask import g
    if g.pop("lifetime_counted", False) and not g.pop("lifetime_on_close", False):
        lifetime.request_finished(g.get("lifetime_rid"))


@app.before_request
def _guard():
    if not ACCESS.host_ok(request.host):
        abort(403)                                   # DNS rebinding (only IP hosts of this PC)
    if request.headers.get("Sec-Fetch-Site") == "cross-site":
        abort(403)
    origin = request.headers.get("Origin")
    if request.method not in ("GET", "HEAD", "OPTIONS") and origin \
            and origin.split("//", 1)[-1] != request.host:
        abort(403)                                   # CSRF: a page from another origin
    remote = request.remote_addr or ""
    if ACCESS.is_local(remote):
        return None
    # another device on the network (only when phone access is on)
    if not ACCESS.bound_lan or not ACCESS.remote_allowed(remote):
        abort(403)
    if request.path.startswith(LOCAL_ONLY):
        return err("this can only be done from the PC", 403)
    if request.path in PAIR_OPEN:
        return None
    if not ACCESS.valid(request.cookies.get(access.COOKIE)):
        if request.method == "GET" and not request.path.startswith("/api/"):
            return redirect("/pair")
        return err("this device isn't paired. Open the dashboard address to pair it.", 401)


def _counted_stream(it, rid):
    """Yield a streamed response and count the request done when the stream
    ends for any reason. Werkzeug doesn't always call close() when the browser
    drops the connection, but a dropped generator is closed when it's freed,
    which runs this finally."""
    try:
        yield from it
    finally:
        try:
            if hasattr(it, "close"):
                it.close()
        finally:
            lifetime.request_finished(rid)


@app.after_request
def _close_hook(resp):
    from flask import g
    if g.get("lifetime_counted") and resp.is_streamed and not resp.direct_passthrough:
        # scans, uploads, FTP downloads: still running after the view returns
        g.lifetime_on_close = True
        rid = g.get("lifetime_rid")
        resp.response = _counted_stream(resp.response, rid)
        resp.call_on_close(lambda: lifetime.request_finished(rid))     # counted once (rid)
    # anything else is counted done at teardown, right after the view returns
    return resp


@app.after_request
def _headers(resp):
    resp.headers.setdefault("X-Frame-Options", "DENY")
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    return resp


# ----------------------------- pages -----------------------------------------
@app.route("/")
def index():
    return render_template("index.html")


# ----------------------------- page lifetime ---------------------------------
@app.post("/api/heartbeat")
def api_heartbeat():
    data = request.get_json(force=True, silent=True) or {}
    lifetime.heartbeat(data.get("page", ""), hidden=bool(data.get("hidden")), revive=bool(data.get("revive")))
    return jsonify({"ok": True})


@app.post("/api/bye")
def api_bye():
    data = request.get_json(force=True, silent=True) or {}
    lifetime.bye(data.get("page", ""))
    return jsonify({"ok": True})


@app.post("/api/notify-test")
def api_notify_test():
    import notify
    try:
        notify.send("PS Homebrew Dashboard",
                    "Notifications work. You will see one when a backup, install or auto-send finishes.", wait=True)
    except Exception as e:
        return err(f"couldn't show a notification: {e}", 500)
    return jsonify({"ok": True})


@app.get("/api/lifetime")
def api_lifetime():
    return jsonify({"ok": True, "pages": lifetime.open_pages(), "seen": lifetime._state["seen"],
                    "inflight": lifetime._state["inflight"], "open": lifetime.open_requests(),
                    "busy": bool(_background_busy()),
                    "keep_running": bool(load_config()["app"].get("keep_running"))})


def _background_busy():
    """A job that must finish even with no page open."""
    import remoteinstall
    remoteinstall._expire()
    # a package the console fetched from us in the last 5 minutes: still installing
    serving = any(time.time() - s["last"] < 300 for s in list(remoteinstall.SHARES.values()))
    return (serving or features.AUTOBACKUP.status.get("running") or features.WATCH.busy
            or bool(features.FREEZER.items))      # frozen values stop if the dashboard stops


# ----------------------------- phone access ----------------------------------
@app.get("/pair")
def pair_page():
    return app.response_class(access.PAIR_PAGE, mimetype="text/html")


@app.post("/api/pair")
def api_pair():
    data = request.get_json(force=True, silent=True) or {}
    token, problem = ACCESS.pair(data.get("code", ""), data.get("name") or request.remote_addr)
    if problem:
        return err(problem, 403)
    features.log_event("access", f"paired a device at {request.remote_addr}")
    resp = jsonify({"ok": True})
    resp.set_cookie(access.COOKIE, token, max_age=365 * 86400, httponly=True, samesite="Strict", path="/")
    return resp


@app.get("/api/access")
def api_access():
    cfg = load_config()
    code = ACCESS.current_code()
    return jsonify({"ok": True, "enabled": bool(cfg["app"].get("lan_access")), "listening": ACCESS.bound_lan,
                    "urls": ACCESS.urls(), "devices": ACCESS.devices(),
                    "code": code["code"] if code else None,
                    "code_secs": int(code["expires"] - time.time()) if code else 0})


@app.post("/api/access")
def api_access_set():
    data = request.get_json(force=True, silent=True) or {}
    with CONFIG_LOCK:
        cfg = load_config()
        cfg["app"]["lan_access"] = bool(data.get("enabled"))
        save_config(cfg)
    features.log_event("access", f"phone access {'turned on' if cfg['app']['lan_access'] else 'turned off'}")
    return api_access()


@app.post("/api/access/code")
def api_access_code():
    ACCESS.new_code()
    return api_access()


@app.post("/api/access/remove")
def api_access_remove():
    ACCESS.remove(str((request.get_json(force=True, silent=True) or {}).get("id", "")))
    return api_access()


# ----------------------------- config API ------------------------------------
@app.get("/api/config")
def api_get_config():
    return jsonify({"ok": True, "config": load_config(), "version": VERSION})


@app.post("/api/config")
def api_set_config():
    with CONFIG_LOCK:            # read-modify-write as one step (theme click vs. Save)
        old_ip = load_config()["ps4"].get("ip")
        resp = _set_config()
        saved = resp.get_json(silent=True) if hasattr(resp, "get_json") else None
        new_ip = (saved or {}).get("config", {}).get("ps4", {}).get("ip", old_ip)   # what was saved, no re-read
    console_changed(old_ip, new_ip)       # outside the lock: it may wait for a PS4Debug command
    return resp


def _set_config():
    data = request.get_json(force=True, silent=True) or {}
    cfg = load_config()
    if isinstance(data.get("app"), dict):
        for k, v in data["app"].items():
            if k in ("setup_done", "check_updates", "keep_running", "notifications"):
                cfg["app"][k] = bool(v)
            elif k == "theme" and v in ("auto", "dark", "light"):
                cfg["app"][k] = v
            elif k == "store_source":
                v = str(v or "").strip().rstrip("/")
                if v and not re.match(r"^https?://[^\s/]+[^\s]*$", v):
                    return err("the store address must start with http:// or https://")
                cfg["app"][k] = v[:200]
    for tgt in ("ps4", "ps5"):
        if tgt in data and isinstance(data[tgt], dict):
            for k, v in data[tgt].items():
                if k not in cfg[tgt]:
                    continue
                if k.endswith("_port"):
                    try:
                        port = int(v)                 # keep ports numeric
                        if not 0 <= port <= 65535:
                            raise ValueError
                        cfg[tgt][k] = port
                    except (TypeError, ValueError):
                        return err(f"{tgt} {k.replace('_', ' ')} must be a number from 0 to 65535")
                elif k == "pkg_dirs":
                    items = v if isinstance(v, list) else str(v).splitlines()
                    cfg[tgt][k] = [str(d).strip().strip('"') for d in items if str(d).strip()]
                elif k == "auto_send":
                    cfg[tgt][k] = bool(v)
                elif k == "firmware":
                    v = str(v).strip()
                    if v and not re.fullmatch(r"\d{1,2}\.\d{2}", v):
                        return err("firmware must look like 9.00")
                    cfg[tgt][k] = v
                elif k == "ip":
                    v = str(v).strip()
                    try:
                        ipaddress.ip_address(v)
                    except ValueError:
                        return err(f"{tgt} IP must be an address like 192.168.1.20")
                    cfg[tgt][k] = v
                else:
                    cfg[tgt][k] = str(v).strip()
    save_config(cfg)
    return jsonify({"ok": True, "config": cfg})


# ----------------------------- status ----------------------------------------
@app.get("/api/status")
def api_status():
    target = request.args.get("target", "ps4")
    try:
        c = tgt_cfg(target)
    except ValueError as e:
        return err(e)
    def as_port(v):
        try:
            p = int(v or 0)
            return p if 0 <= p <= 65535 else None
        except (TypeError, ValueError):
            return None                                   # hand-edited junk in config.json

    ports = {}
    loader = {9090, 9020, 9021, as_port(c.get("payload_port"))} - {None, 0}
    for key in c:
        if key.endswith("_port"):
            port = as_port(c[key])
            if port is None:
                ports[key] = {"port": c[key], "open": None, "disabled": True}  # invalid: fix in Settings
            elif not port:
                ports[key] = {"port": 0, "open": None, "disabled": True}     # 0 = not used
            elif key == "payload_port" or port in loader:
                # The binloader is a one-shot payload receiver: ANY connection is
                # treated as an incoming ELF, so a probe would consume/close its
                # listener. Never auto-probe it -- report as send-only.
                ports[key] = {"port": c[key], "open": None, "sendonly": True}
            elif key == "ftp_port":
                ports[key] = {"port": port, "open": probe_ftp(c["ip"], port)}
            else:
                ports[key] = {"port": port, "open": probe_port(c["ip"], port)}
    return jsonify({"ok": True, "target": target, "ip": c["ip"], "ports": ports})


# ----------------------------- payload sender --------------------------------
@app.post("/api/payload")
def api_payload():
    """Send an uploaded payload/ELF to the console's running loader port.

    The binloader is a one-shot receiver, so we NEVER probe it. With wait=1 we
    simply retry the real connect-and-send until the loader is armed (the
    connection itself carries the payload), then deliver it the instant it opens.
    """
    target = request.form.get("target", "ps4")
    try:
        c = tgt_cfg(target)
    except ValueError as e:
        return err(e)
    f = request.files.get("file")
    if not f:
        return err("no file uploaded")
    try:
        port = int(request.form.get("port") or c["payload_port"])
        wait_timeout = min(int(request.form.get("wait_timeout") or 60), 300)
    except ValueError:
        return err("port and wait timeout must be numbers")
    blob = f.read()
    wait = str(request.form.get("wait", "")).lower() in ("1", "true", "on", "yes")
    res = send_payload_blob(c["ip"], port, blob, wait, wait_timeout)
    features.log_event("payload", f"sent {f.filename} ({len(blob)} bytes) to {c['ip']}:{port}"
                       if res["ok"] else f"sending {f.filename} failed: {res['error']}", ok=res["ok"])
    if not res["ok"]:
        return err(res["error"], 502)
    return jsonify({**res, "name": f.filename})


def send_payload_blob(ip, port, blob, wait=False, wait_timeout=60):
    """Connect to the loader and send blob. With wait, retry until it is armed.

    While waiting, use a short per-attempt timeout so a dropped SYN (closed port
    on a real PS4) doesn't stall each poll; give a single shot longer.
    """
    conn_timeout = 2 if wait else 8
    deadline = time.time() + wait_timeout
    attempts = 0
    last_err = None
    while True:
        attempts += 1
        try:
            s = socket.create_connection((ip, port), timeout=conn_timeout)
        except OSError as e:              # loader not armed yet: safe to retry
            last_err = e
            if not wait or time.time() >= deadline:
                break
            time.sleep(0.6)
            continue
        # Connected: the loader now treats whatever arrives as the payload.
        # Never retry from here, or a half-sent payload could run and then a
        # second copy be sent. Give the transfer itself plenty of time.
        try:
            with s:
                s.settimeout(60)
                s.sendall(blob)
            return {"ok": True, "sent": len(blob), "ip": ip, "port": port, "attempts": attempts}
        except OSError as e:
            return {"ok": False, "attempts": attempts,
                    "error": f"connected to the loader at {ip}:{port} but the transfer failed: {e}. "
                             f"Not retried, because the loader may have started a partial payload; "
                             f"reload the loader on the console and send again."}
    hint = " (loader not armed within timeout)" if wait else ""
    return {"ok": False, "attempts": attempts,
            "error": f"could not reach loader at {ip}:{port} after {attempts} attempt(s): {last_err}{hint}"}


# ----------------------------- FTP file manager ------------------------------
@app.get("/api/ftp/list")
def api_ftp_list():
    target = request.args.get("target", "ps4")
    path = request.args.get("path", "/")
    try:
        c = tgt_cfg(target)
    except ValueError as e:
        return err(e)
    try:
        ftp = ftp_connect(c)
    except Exception as e:
        return err(f"FTP connect failed: {str(e) or type(e).__name__} "
                   f"(trying {c['ip']}:{c['ftp_port']})", 502)
    try:
        ftp.cwd(path)
        entries = []
        lines = []
        ftp.retrlines("LIST", lines.append)
        for ln in lines:
            e = parse_ls_line(ln)
            if e and e["name"] not in (".", ".."):
                entries.append(e)
        entries.sort(key=lambda x: (x["type"] != "dir", x["name"].lower()))
        return jsonify({"ok": True, "path": path, "entries": entries})
    except Exception as e:
        return err(f"LIST failed: {e}", 502)
    finally:
        try:
            ftp.quit()
        except Exception:
            pass


SEARCH_SKIP = {"/dev", "/proc"}   # device/pseudo dirs: slow or hang on LIST
SEARCH_MAX_RESULTS = 1000
SEARCH_MAX_DIRS = 20000
SEARCH_MAX_SECS = 180


@app.get("/api/ftp/search")
def api_ftp_search():
    """Recursively search file/folder names under a path. Streams NDJSON lines:
    {"hit":{...}} per match, {"progress":{...}} every few folders, and a final
    {"done":{...}}. Uses one FTP connection; never follows symlinks."""
    import fnmatch
    target = request.args.get("target", "ps4")
    root = request.args.get("path", "/") or "/"
    q = request.args.get("q", "").strip()
    if not q:
        return err("enter something to search for")
    try:
        c = tgt_cfg(target)
    except ValueError as e:
        return err(e)
    try:
        ftp = ftp_connect(c)
    except Exception as e:
        return err(f"FTP connect failed: {str(e) or type(e).__name__} "
                   f"(trying {c['ip']}:{c['ftp_port']})", 502)

    ql = q.lower()
    wild = any(ch in q for ch in "*?[")

    def match(name):
        n = name.lower()
        return fnmatch.fnmatchcase(n, ql) if wild else ql in n

    def line(obj):
        return json.dumps(obj) + "\n"

    def walk():
        t0 = time.time()
        queue = [root.rstrip("/") or "/"]
        dirs = hits = errors = 0
        reason = None
        try:
            while queue:
                d = queue.pop(0)
                if time.time() - t0 > SEARCH_MAX_SECS:
                    reason = f"stopped after {SEARCH_MAX_SECS}s"; break
                if dirs >= SEARCH_MAX_DIRS:
                    reason = f"stopped after {SEARCH_MAX_DIRS} folders"; break
                lines = []
                try:
                    ftp.cwd(d)
                    ftp.retrlines("LIST", lines.append)
                except ftplib.error_perm:
                    errors += 1
                    continue
                dirs += 1
                base = d if d.endswith("/") else d + "/"
                for ln in lines:
                    e = parse_ls_line(ln)
                    if not e or e["name"] in (".", ".."):
                        continue
                    full = base + e["name"]
                    if match(e["name"]):
                        hits += 1
                        yield line({"hit": {**e, "path": full, "dir": d}})
                        if hits >= SEARCH_MAX_RESULTS:
                            reason = f"first {SEARCH_MAX_RESULTS} matches shown"; break
                    if e["type"] == "dir" and full not in SEARCH_SKIP:
                        queue.append(full)
                if reason:
                    break
                if dirs % 10 == 0:
                    yield line({"progress": {"dirs": dirs, "hits": hits, "current": d}})
        except Exception as e:  # connection dropped mid-walk
            reason = f"FTP error: {e}"
        finally:
            try:
                ftp.quit()
            except Exception:
                pass
        yield line({"done": {"dirs": dirs, "hits": hits, "errors": errors,
                             "secs": round(time.time() - t0, 1), "stopped": reason}})

    resp = app.response_class(walk(), mimetype="application/x-ndjson",
                              headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})
    resp.call_on_close(ftp.close)    # also closes it if the browser leaves before the walk starts
    return resp


def parse_ls_line(ln):
    """Parse a UNIX-style LIST line into {name,type,size}."""
    parts = ln.split(maxsplit=8)
    if len(parts) < 9:
        return None
    perms = parts[0]
    try:
        size = int(parts[4])
    except ValueError:
        size = 0
    name = parts[8]
    typ = "dir" if perms.startswith("d") else ("link" if perms.startswith("l") else "file")
    if typ == "link" and "->" in name:
        name = name.split(" -> ")[0]
    return {"name": name, "type": typ, "size": size, "perms": perms}


@app.get("/api/ftp/download")
def api_ftp_download():
    target = request.args.get("target", "ps4")
    path = request.args.get("path")
    if not path:
        return err("missing path")
    try:
        c = tgt_cfg(target)
    except ValueError as e:
        return err(e)
    try:
        ftp = ftp_connect(c)
    except Exception as e:
        return err(f"FTP connect failed: {str(e) or type(e).__name__} "
                   f"(trying {c['ip']}:{c['ftp_port']})", 502)
    # stream straight from the console to the browser: game dumps and packages
    # can be many GB, so never hold the whole file in memory
    try:
        ftp.voidcmd("TYPE I")
        try:
            size = ftp.size(path)
        except ftplib.all_errors:
            size = None
        # byte ranges (video seeking; iPhones need them to play video at all)
        start, end = 0, (size - 1 if size is not None else None)     # 0-byte file: end = -1, nothing to send
        rng = re.fullmatch(r"bytes=(\d+)-(\d*)", request.headers.get("Range", "").strip())
        partial = bool(rng and size)
        if partial:
            start = int(rng[1])
            end = min(int(rng[2]) if rng[2] else size - 1, size - 1)
            if start >= size or end < start:
                ftp.close()
                return app.response_class(status=416, headers={"Content-Range": f"bytes */{size}"})
        conn = ftp.transfercmd(f"RETR {path}", rest=start or None)
    except Exception as e:
        ftp.close()
        return err(f"download failed: {e}", 404 if isinstance(e, ftplib.error_perm) else 502)

    def stream():
        left = (end - start + 1) if end is not None else None
        try:
            while left is None or left > 0:
                chunk = conn.recv(1024 * 1024 if left is None else min(1024 * 1024, left))
                if not chunk:
                    break
                if left is not None:
                    left -= len(chunk)
                yield chunk
        finally:
            conn.close()
            if partial and left == 0 and end < size - 1:
                # stopped before the end of the file on purpose (a byte range): the
                # server's "transfer aborted" reply can take seconds; don't wait for it
                ftp.close()
            else:
                try:
                    ftp.voidresp()
                    ftp.quit()
                except Exception:
                    ftp.close()

    from urllib.parse import quote
    name = os.path.basename(path.rstrip("/")) or "download.bin"
    # inline=1 shows pictures/videos in the page (capture viewer). Only those
    # types, and sandboxed: a console file must never run as a page here.
    import mimetypes
    mime = mimetypes.guess_type(name)[0] or "application/octet-stream"
    inline = request.args.get("inline") == "1" and mime.split("/")[0] in ("image", "video")
    headers = {"Content-Disposition": f"{'inline' if inline else 'attachment'}; filename*=UTF-8''{quote(name)}",
               "Content-Security-Policy": "sandbox; default-src 'none'"}
    if size is not None:
        headers["Content-Length"] = str(end - start + 1)
        headers["Accept-Ranges"] = "bytes"
    if partial:
        headers["Content-Range"] = f"bytes {start}-{end}/{size}"
    resp = app.response_class(stream(), status=206 if partial else 200,
                              mimetype=mime if inline else "application/octet-stream", headers=headers)
    resp.call_on_close(conn.close)      # HEAD, or the browser gave up before streaming
    resp.call_on_close(ftp.close)
    return resp


@app.post("/api/ftp/upload")
def api_ftp_upload():
    target = request.form.get("target", "ps4")
    path = request.form.get("path", "/")
    f = request.files.get("file")
    if not f:
        return err("no file uploaded")
    try:
        c = tgt_cfg(target)
    except ValueError as e:
        return err(e)
    try:
        ftp = ftp_connect(c)
    except Exception as e:
        return err(f"FTP connect failed: {str(e) or type(e).__name__} "
                   f"(trying {c['ip']}:{c['ftp_port']})", 502)
    # relpath: "folder/sub/file.txt" when a whole folder is uploaded (dragged or picked)
    rel = (request.form.get("relpath") or f.filename or "").replace("\\", "/").strip("/")
    parts = rel.split("/")
    if not rel or any(p in ("", ".", "..") for p in parts):
        ftp.close()
        return err("bad file name")
    base = path.rstrip("/")
    dest = base + "/" + rel
    try:
        acc = base
        for p in parts[:-1]:                       # create the folders of a folder upload
            acc += "/" + p
            try:
                ftp.mkd(acc)
            except ftplib.error_perm:
                pass                               # already there
        ftp.storbinary(f"STOR {dest}", f.stream)
        return jsonify({"ok": True, "dest": dest})
    except Exception as e:
        return err(f"upload failed: {e}", 502)
    finally:
        try:
            ftp.quit()
        except Exception:
            pass


TEXT_MAX = 512 * 1024


@app.get("/api/ftp/text")
def api_ftp_text():
    """Read a small text file from the console (for viewing/editing)."""
    target, path = request.args.get("target", "ps4"), request.args.get("path", "")
    if not path.startswith("/"):
        return err("missing path")
    try:
        ftp = ftp_connect(tgt_cfg(target))
    except Exception as e:
        return err(f"FTP connect failed: {e}", 502)
    try:
        try:
            size = ftp.size(path)
        except ftplib.all_errors:
            size = None
        if size is not None and size > TEXT_MAX:
            return err(f"too big to edit here ({size // 1024} KB; the limit is {TEXT_MAX // 1024} KB). Download it instead.")
        buf = io.BytesIO()
        ftp.retrbinary(f"RETR {path}", buf.write)
        data = buf.getvalue()
        if len(data) > TEXT_MAX:
            return err("too big to edit here. Download it instead.")
        if b"\x00" in data[:8192]:
            return err("that's a binary file, not text. Download it instead.")
        bom = data.startswith(b"\xef\xbb\xbf")
        try:
            text, enc = data.decode("utf-8-sig"), "utf-8"
        except UnicodeDecodeError:
            text, enc = data.decode("latin-1"), "latin-1"     # byte-for-byte: saving gives the same bytes back
        n_crlf, n_lf = text.count("\r\n"), text.count("\n")
        crlf = n_crlf > 0 and n_crlf * 2 >= n_lf      # mostly CRLF: save with CRLF
        mixed = 0 < n_crlf < n_lf                       # some of each: saving makes them all the same
        # the browser shows (and returns) plain \n; the save puts the original endings back
        return jsonify({"ok": True, "path": path, "text": text.replace("\r\n", "\n"), "encoding": enc,
                        "crlf": crlf, "mixed": mixed, "bom": bom, "size": len(data)})
    except ftplib.error_perm as e:
        return err(f"can't read it: {e}", 404)
    except ftplib.all_errors as e:
        return err(f"FTP error: {e}", 502)
    finally:
        try:
            ftp.quit()
        except Exception:
            ftp.close()


@app.post("/api/ftp/text")
def api_ftp_text_save():
    data = request.get_json(force=True, silent=True) or {}
    path, text = str(data.get("path", "")), data.get("text")
    enc = "latin-1" if data.get("encoding") == "latin-1" else "utf-8"
    if not path.startswith("/") or not isinstance(text, str):
        return err("missing path or text")
    text = text.replace("\r\n", "\n")
    if data.get("crlf"):
        text = text.replace("\n", "\r\n")                  # keep the file's Windows line endings
    try:
        blob = text.encode(enc)
    except UnicodeEncodeError as e:
        # never silently switch the file to another encoding: that would change
        # every existing non-ASCII byte in it
        bad = text[e.start:e.end]
        return err(f"the character {bad!r} can't be stored in this file's encoding ({enc}). Remove it and save again.")
    if enc == "utf-8" and data.get("bom"):
        blob = b"\xef\xbb\xbf" + blob
    if len(blob) > TEXT_MAX:
        return err("too big")
    try:
        ftp = ftp_connect(tgt_cfg(data.get("target", "ps4")))
    except Exception as e:
        return err(f"FTP connect failed: {e}", 502)
    try:
        ftp.storbinary(f"STOR {path}", io.BytesIO(blob))
        features.log_event("file", f"edited {path} ({len(blob)} bytes)")
        return jsonify({"ok": True, "size": len(blob)})
    except ftplib.all_errors as e:
        return err(f"save failed: {e}", 502)
    finally:
        try:
            ftp.quit()
        except Exception:
            ftp.close()


@app.post("/api/ftp/op")
def api_ftp_op():
    """delete file, remove dir, make dir, or rename/move (op=rename, to=new path)."""
    data = request.get_json(force=True, silent=True) or {}
    target = data.get("target", "ps4")
    op = data.get("op")
    path = data.get("path")
    dest = str(data.get("to") or "").strip()
    if not path or not str(path).startswith("/") or op not in ("delete", "rmdir", "mkdir", "rename"):
        return err("need op in {delete,rmdir,mkdir,rename} and a path")
    if op == "rename" and (not dest.startswith("/") or dest.rstrip("/") == str(path).rstrip("/")):
        return err("give the new full path, starting with /")
    try:
        c = tgt_cfg(target)
    except ValueError as e:
        return err(e)
    try:
        ftp = ftp_connect(c)
    except Exception as e:
        return err(f"FTP connect failed: {str(e) or type(e).__name__} "
                   f"(trying {c['ip']}:{c['ftp_port']})", 502)
    try:
        if op == "delete":
            ftp.delete(path)
        elif op == "rmdir":
            ftp.rmd(path)
        elif op == "rename":
            ftp.rename(path, dest)                 # RNFR/RNTO: rename, or move to another folder
            features.log_event("file", f"renamed {path} -> {dest}")
            return jsonify({"ok": True, "op": op, "path": path, "to": dest})
        else:
            ftp.mkd(path)
        return jsonify({"ok": True, "op": op, "path": path})
    except Exception as e:
        return err(f"{op} failed: {e}", 502)
    finally:
        try:
            ftp.quit()
        except Exception:
            pass


# ----------------------------- PS4Debug (PS4 only) ---------------------------
def require_ps4debug():
    if ps4debug is None:
        raise RuntimeError("ps4debug library not installed (pip install ps4debug)")


@app.get("/api/ps4/procs")
def api_ps4_procs():
    try:
        require_ps4debug()
        c = tgt_cfg("ps4")
    except Exception as e:
        return err(e)

    async def go():
        ps4 = ps4debug.PS4Debug(c["ip"], int(c.get("ps4debug_port") or 744))
        procs = await ps4.get_processes()
        # names are fixed-size C strings; drop anything after the first NUL
        return [{"name": str(p.name).split("\x00", 1)[0], "pid": p.pid} for p in procs]

    try:
        procs = run_async(go())
        procs.sort(key=lambda p: p["name"].lower())
        return jsonify({"ok": True, "processes": procs})
    except Exception as e:
        return ps4dbg_err(e)


@app.get("/api/ps4/kbase")
def api_ps4_kbase():
    try:
        require_ps4debug()
        c = tgt_cfg("ps4")
    except Exception as e:
        return err(e)

    async def go():
        ps4 = ps4debug.PS4Debug(c["ip"], int(c.get("ps4debug_port") or 744))
        return await ps4.get_kernel_base()

    try:
        kb = run_async(go())
        if not kb:
            return err("kernel base unavailable (payload build may lack kernel RPC)", 502)
        return jsonify({"ok": True, "kernel_base": f"0x{kb:X}"})
    except Exception as e:
        return ps4dbg_err(e)


@app.post("/api/ps4/read")
def api_ps4_read():
    """Read process memory and return a hex dump. (Read-only.)"""
    data = request.get_json(force=True, silent=True) or {}
    try:
        require_ps4debug()
        c = tgt_cfg("ps4")
    except Exception as e:
        return err(e)

    pid_s = str(data.get("pid", "")).strip()
    addr_s = str(data.get("addr", "")).strip()
    len_s = str(data.get("length", "")).strip() or "256"
    from_region_start = bool(data.get("region_start"))
    try:
        pid = int(pid_s)
    except ValueError:
        return err(f"PID must be a number (got '{pid_s}')")
    try:
        length = int(len_s, 0)
    except ValueError:
        return err(f"Length must be a number of bytes, e.g. 256 (got '{len_s}')")
    if not 1 <= length <= MAX_VIEW:
        return err(f"Length must be between 1 and {MAX_VIEW} (use Download for whole regions)")
    addr = None
    if addr_s:
        try:
            addr = int(addr_s, 0)
        except ValueError:
            return err(f"Address must be hex like 0x400000 (got '{addr_s}')")
        if not 0 <= addr <= 0xFFFFFFFFFFFFFFFF - length:
            return err("Address is outside the 64-bit address range")

    async def go():
        ps4 = ps4debug.PS4Debug(c["ip"], int(c.get("ps4debug_port") or 744))
        a = addr
        maps = list(await ps4.get_process_maps(pid) or [])
        if not maps:
            return None, None, None
        if a is None:
            # no address given: use the process's lowest executable mapping
            exe = [m for m in maps if m.prot & 0x4] or [m for m in maps if m.prot & 1] or maps
            a = min(m.start for m in exe)
        region = find_region(maps, a)
        if region is not None and from_region_start:
            a = region.start
        if region is None:
            # PS4Debug returns zeros for unmapped reads; refuse instead of faking data
            return a, None, "unmapped"
        if not region.prot & 1:
            return a, region, "noread"
        n = min(length, region.end - a)   # never read past the end of the region
        return a, region, await ps4.read_memory(pid, a, length=n)

    try:
        a, region, blob = run_async(go())
        if a is None:
            return err("no memory maps found for that PID", 502)
        if blob == "unmapped":
            return err(f"0x{a:X} is not mapped in PID {pid}. Leave Address blank to start at the process base.")
        if blob == "noread":
            return err(f"0x{a:X} is in '{map_name(region)}', which has no read permission ({prot_str(region.prot)})")
        if blob is None:
            return err(f"read failed at 0x{a:X} (bad PID, or address not mapped)", 502)
        return jsonify({"ok": True, "addr": f"0x{a:X}", "auto_addr": addr is None,
                        "length": len(blob), "hex": hexdump(bytes(blob), a),
                        "b64": base64.b64encode(bytes(blob)).decode("ascii"),
                        "region": map_json(region)})
    except Exception as e:
        return ps4dbg_err(e)


MAX_VIEW = 0x10000            # 64 KB per on-screen page
MAX_DUMP = 256 * 1024 * 1024  # cap a single region download at 256 MB
DUMP_CHUNK = 0x10000


def find_region(maps, a):
    """Most specific region containing a. PS4Debug also reports a huge reserved
    no-permission entry covering the whole user space, so pick the smallest."""
    hits = [m for m in maps if m.start <= a < m.end]
    return min(hits, key=lambda m: m.end - m.start) if hits else None


def map_name(m):
    return str(m.name).split("\x00", 1)[0] or "(unnamed)"


def prot_str(p):
    return ("r" if p & 1 else "-") + ("w" if p & 2 else "-") + ("x" if p & 4 else "-")


def map_json(m):
    return {"name": map_name(m), "start": f"0x{m.start:X}", "end": f"0x{m.end:X}",
            "size": m.end - m.start, "prot": prot_str(m.prot), "readable": bool(m.prot & 1)}


@app.get("/api/ps4/maps")
def api_ps4_maps():
    """List every memory region of a process (the process's full layout)."""
    try:
        require_ps4debug()
        c = tgt_cfg("ps4")
        pid = int(request.args.get("pid", ""))
    except ValueError:
        return err("PID must be a number")
    except Exception as e:
        return err(e)

    async def go():
        return list(await ps4debug.PS4Debug(c["ip"], int(c.get("ps4debug_port") or 744)).get_process_maps(pid) or [])

    try:
        maps = run_async(go())
    except Exception as e:
        return ps4dbg_err(e)
    if not maps:
        return err("no memory maps found for that PID", 502)
    out = [map_json(m) for m in sorted(maps, key=lambda m: m.start)]
    readable = sum(m["size"] for m in out if m["readable"])
    return jsonify({"ok": True, "pid": pid, "count": len(out),
                    "readable_bytes": readable, "maps": out})


@app.get("/api/ps4/dump")
def api_ps4_dump():
    """Download a whole memory region as a .bin file (read-only, streamed)."""
    try:
        require_ps4debug()
        c = tgt_cfg("ps4")
        pid = int(request.args.get("pid", ""))
        addr = int(request.args.get("addr", ""), 0)
    except ValueError:
        return err("pid and addr are required (addr like 0x400000)")
    except Exception as e:
        return err(e)

    ps4 = ps4debug.PS4Debug(c["ip"], int(c.get("ps4debug_port") or 744))
    try:
        maps = run_async(ps4.get_process_maps(pid), 8) or []
    except Exception as e:
        return ps4dbg_err(e)
    region = find_region(maps, addr)
    if region is None:
        return err(f"0x{addr:X} is not mapped in PID {pid}")
    if not region.prot & 1:
        return err(f"region '{map_name(region)}' has no read permission")
    start, end = region.start, region.end
    if end - start > MAX_DUMP:
        return err(f"region is {(end - start) // 1048576} MB; downloads are capped at "
                   f"{MAX_DUMP // 1048576} MB")

    def stream():
        a = start
        while a < end:
            n = min(DUMP_CHUNK, end - a)
            blob = run_async(ps4.read_memory(pid, a, length=n), 15)
            yield bytes(blob) if blob is not None else b"\x00" * n
            a += n

    safe = "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in map_name(region))[:40]
    fname = f"pid{pid}_{safe}_0x{start:X}-0x{end:X}.bin"
    return app.response_class(stream(), mimetype="application/octet-stream", headers={
        "Content-Disposition": f'attachment; filename="{fname}"',
        "Content-Length": str(end - start)})


@app.post("/api/ps4/notify")
def api_ps4_notify():
    data = request.get_json(force=True, silent=True) or {}
    msg = str(data.get("message", "Hello from PS Homebrew Dashboard"))
    try:
        require_ps4debug()
        c = tgt_cfg("ps4")
    except Exception as e:
        return err(e)

    async def go():
        ps4 = ps4debug.PS4Debug(c["ip"], int(c.get("ps4debug_port") or 744))
        return await ps4.notify(msg)

    try:
        run_async(go())
        features.log_event("notify", msg)
        return jsonify({"ok": True})
    except Exception as e:
        features.log_event("notify", msg, ok=False, error=str(e))
        return ps4dbg_err(e)


@app.post("/api/ps4/reboot")
def api_ps4_reboot():
    try:
        require_ps4debug()
        c = tgt_cfg("ps4")
    except Exception as e:
        return err(e)

    async def go():
        # PS4Debug reboots without sending a status reply, so the library's
        # reboot() would wait until it times out. Send the command only, then
        # drop the shared connection: the console is going away.
        from ps4debug import commands
        ps4 = ps4debug.PS4Debug(c["ip"], int(c.get("ps4debug_port") or 744))
        key = (ps4.pool.host, ps4.pool.port) if hasattr(ps4.pool, "host") else None
        async with ps4.pool.get_socket() as (r, w):
            await ps4.send_command(commands.CONSOLE_REBOOT, status=False, reader=r, writer=w)
        conn = _CONNS.pop(key, None) if key else None
        if conn:
            conn[1].close()

    try:
        run_async(go())
        features.log_event("reboot", "reboot command sent")
        return jsonify({"ok": True})
    except Exception as e:
        return ps4dbg_err(e)


def hexdump(data, base=0):
    out = []
    for i in range(0, len(data), 16):
        chunk = data[i:i + 16]
        hexs = " ".join(f"{b:02X}" for b in chunk)
        hexs = f"{hexs:<47}"
        ascii_ = "".join(chr(b) if 32 <= b < 127 else "." for b in chunk)
        out.append(f"{base + i:016X}  {hexs}  {ascii_}")
    return "\n".join(out)


features.init(app, globals())


def main():
    import webbrowser
    url = f"http://127.0.0.1:{PORT}"
    open_browser = getattr(sys, "frozen", False) and "--no-browser" not in sys.argv
    # Windows lets a second server bind the same port (SO_REUSEADDR), and then
    # requests land on either copy at random. So check first: if something is
    # already listening, it's the dashboard; just open it.
    try:
        socket.create_connection(("127.0.0.1", PORT), timeout=0.5).close()
        print(f"The dashboard is already running at {url}")
        if open_browser:
            webbrowser.open(url)
        return
    except OSError:
        pass
    print(f"PS Homebrew Dashboard v{VERSION} -> {url}")
    print(f"settings and data: {HOME_DIR}")
    print("It stops by itself when you close the dashboard page (unless Settings says keep running).")
    host = "127.0.0.1"
    if load_config()["app"].get("lan_access"):
        host = "0.0.0.0"               # phone access: devices must pair (see access.py)
        ACCESS.bound_lan = True
        print("Phone access is ON: paired devices can open " + ", ".join(ACCESS.urls()))
    if open_browser:
        # the .exe has no start.bat: open the page once the server is up
        threading.Timer(1.5, lambda: webbrowser.open(url)).start()
    lifetime.watch(keep_running=lambda: bool(load_config()["app"].get("keep_running")),
                   busy=_background_busy,
                   on_exit=lambda: print("The dashboard page was closed, so the dashboard stopped. "
                                         "Start it again any time."))
    app.run(host=host, port=PORT, debug=False, threaded=True)


if __name__ == "__main__":
    main()
