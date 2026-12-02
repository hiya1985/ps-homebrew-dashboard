"""Extra dashboard features, registered as a Flask blueprint by app.py.

  * activity log         - every notification / payload / reboot / restore is recorded
  * memory search        - read-only value scan + narrow-down over PS4Debug
  * installed games      - /user/app titles, versions, sizes, icons (read from app.pkg over FTP)
  * package upload       - local .pkg browser with header checks, streamed FTP upload
  * save backup/restore  - zip a game's encrypted save folder to the PC and put it back
  * payload favourites   - stored payloads, one-click send, auto-send when the console boots
  * storage overview     - what is using space on the console

Everything talks to the console through the helpers app.py hands to init().
"""
import asyncio
import concurrent.futures
import ftplib
import ipaddress
import urllib.request
import json
import os
import re
import socket
import struct
import subprocess
import threading
import time
import uuid
import zipfile
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

from flask import Blueprint, Response, jsonify, request, send_file

try:
    import numpy as np
except Exception:  # pragma: no cover
    np = None

bp = Blueprint("features", __name__)
C = SimpleNamespace()          # helpers from app.py, filled by init()
DATA = None                    # <app>/data


def init(app, ctx):
    global DATA
    for k in ("ftp_connect", "tgt_cfg", "err", "ps4dbg_err", "ps4debug", "load_config",
              "save_config", "parse_ls_line", "probe_port", "probe_ftp", "send_payload_blob",
              "map_name", "prot_str", "find_region", "run_async", "APP_DIR", "HOME_DIR",
              "VERSION", "REPO", "atomic_write_json", "read_json", "CONFIG_LOCK", "drop_conns",
              "console_changed", "RETIRED"):
        setattr(C, k, ctx[k])
    if _forget_old_console not in ctx["CONSOLE_HOOKS"]:
        ctx["CONSOLE_HOOKS"].append(_forget_old_console)
    DATA = Path(C.HOME_DIR) / "data"
    for sub in ("payloads", "backups", "cache/icons"):
        (DATA / sub).mkdir(parents=True, exist_ok=True)
    app.register_blueprint(bp)
    app.before_request(_refuse_while_stopping)
    import pointers                        # pointer scan (its own module; needs the helpers above)
    import cheatfiles                      # GoldHEN / PS4 Cheater cheat files
    import remoteinstall                   # install packages via Remote Package Installer
    import goldhen                         # GoldHEN plugin manager + kernel log
    goldhen.init(app)
    import gamemanager                     # uninstall + update check
    gamemanager.init(app)
    import store                           # homebrew store
    store.init(app)
    import ghextras                        # GoldHEN game patches, cheat downloads, trophies
    ghextras.init(app)
    pointers.init(app)
    cheatfiles.init(app)
    remoteinstall.init(app)
    WATCH.start()
    # never resume freezes after a restart: PIDs change, and a stale PID could
    # point at a different process by now
    items = read_cheats()
    if any(i.get("frozen") for i in items):
        for i in items:
            i["frozen"] = False
        write_cheats(items)


def err(msg, code=400):
    return C.err(msg, code)


def ndjson(gen):
    return Response(gen, mimetype="application/x-ndjson",
                    headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


def jl(obj):
    return json.dumps(obj) + "\n"


def fmt_fw(v):
    """param.sfo SYSTEM_VER (0x09008000) -> '9.00'."""
    if not v:
        return ""
    return f"{(v >> 24) & 0xFF:x}.{(v >> 16) & 0xFF:02x}"


def fw_tuple(s):
    m = re.match(r"^\s*(\d+)\.(\d+)", str(s or ""))
    return (int(m.group(1)), int(m.group(2))) if m else None


# =============================================================================
# activity log
# =============================================================================
_log_lock = threading.Lock()
LOG_MAX = 500


def _log_path():
    return DATA / "activity.json"


def read_log():
    try:
        return C.read_json(_log_path(), [], expect=list)
    except Exception:
        return []


def notify_user(title, text):
    """Desktop notification, if turned on in Settings (on by default)."""
    try:
        if C.load_config()["app"].get("notifications", True):
            import notify
            notify.send(title, text)
    except Exception:
        pass


def log_event(kind, text, ok=True, **extra):
    """Record something the dashboard did to the console."""
    if DATA is None:
        return
    with _log_lock:
        try:
            items = C.read_json(_log_path(), [], expect=list)
        except OSError:
            return              # log file locked: skip this entry rather than wipe the log
        items.append({"t": datetime.now().isoformat(timespec="seconds"), "kind": kind,
                      "text": str(text), "ok": bool(ok), **extra})
        C.atomic_write_json(_log_path(), items[-LOG_MAX:])


@bp.get("/api/activity")
def api_activity():
    kind = request.args.get("kind")
    items = [i for i in read_log() if not kind or i["kind"] == kind]
    return jsonify({"ok": True, "items": items[::-1]})


@bp.post("/api/activity/clear")
def api_activity_clear():
    with _log_lock:
        C.atomic_write_json(_log_path(), [])
    return jsonify({"ok": True})


# =============================================================================
# FTP helpers
# =============================================================================
def ftp_ls(ftp, path):
    lines = []
    ftp.cwd(path)
    ftp.retrlines("LIST", lines.append)
    out = []
    for ln in lines:
        e = C.parse_ls_line(ln)
        if e and e["name"] not in (".", ".."):
            out.append(e)
    return out


def ftp_ls_safe(ftp, path):
    try:
        return ftp_ls(ftp, path)
    except ftplib.all_errors:
        return None


def ftp_read_range(ftp, path, offset, length):
    """Read `length` bytes at `offset` of a remote file (REST + aborted RETR)."""
    ftp.voidcmd("TYPE I")
    conn = ftp.transfercmd(f"RETR {path}", rest=offset or None)
    buf = bytearray()
    try:
        while len(buf) < length:
            chunk = conn.recv(min(65536, length - len(buf)))
            if not chunk:
                break
            buf += chunk
    finally:
        conn.close()
        try:
            ftp.voidresp()          # 426 "transfer aborted" is expected here
        except ftplib.all_errors:
            pass
    return bytes(buf)


def ftp_read_all(ftp, path):
    chunks = []
    ftp.retrbinary(f"RETR {path}", chunks.append)
    return b"".join(chunks)


def ftp_quit(ftp):
    try:
        ftp.quit()
    except Exception:
        try:
            ftp.close()
        except Exception:
            pass


def open_ftp(target="ps4"):
    c = C.tgt_cfg(target)
    try:
        return c, C.ftp_connect(c)
    except Exception as e:
        raise RuntimeError(f"FTP connect failed: {str(e) or type(e).__name__} "
                           f"(trying {c['ip']}:{c['ftp_port']})")


def ftp_walk_size(ftp, path, deadline, max_dirs=4000):
    """Total bytes and file count under path (stops at deadline)."""
    total = files = dirs = 0
    queue = [path]
    complete = True
    while queue:
        if time.time() > deadline or dirs >= max_dirs:
            complete = False
            break
        d = queue.pop()
        ents = ftp_ls_safe(ftp, d)
        dirs += 1
        if ents is None:
            continue
        for e in ents:
            if e["type"] == "dir":
                queue.append(d.rstrip("/") + "/" + e["name"])
            elif e["type"] == "file":
                total += e["size"]
                files += 1
    return {"bytes": total, "files": files, "complete": complete}


# =============================================================================
# PKG / param.sfo parsing
# =============================================================================
PKG_MAGIC = b"\x7fCNT"


def parse_sfo(d):
    if d[:4] != b"\x00PSF":
        raise ValueError("not a param.sfo")
    _, _, kt, dt, n = struct.unpack("<4sIIII", d[:20])
    out = {}
    for i in range(n):
        ko, fmt, ln, _mx, do = struct.unpack("<HHIII", d[20 + i * 16:36 + i * 16])
        k = d[kt + ko:d.index(b"\0", kt + ko)].decode("ascii", "replace")
        raw = d[dt + do:dt + do + ln]
        if fmt == 0x0404:
            out[k] = struct.unpack("<I", raw[:4])[0]
        else:
            out[k] = raw.rstrip(b"\0").decode("utf-8", "replace")
    return out


CATEGORY = {"gd": "game", "gde": "app", "gp": "update", "gpe": "update", "gpc": "update",
            "gpd": "update", "ac": "DLC", "gdc": "app",
            "gdd": "app", "gdi": "system tile", "gdk": "app", "gdl": "app", "gdo": "app"}


def parse_pkg(read):
    """read(offset, length) -> bytes. Returns header + param.sfo info."""
    h = read(0, 0x100)
    if h[:4] != PKG_MAGIC:
        raise ValueError("not a PS4 package (bad magic)")
    count = struct.unpack(">I", h[0x10:0x14])[0]
    table = struct.unpack(">I", h[0x18:0x1C])[0]
    content_id = h[0x40:0x64].rstrip(b"\0").decode("ascii", "replace")
    info = {"content_id": content_id, "title_id": content_id[7:16] if len(content_id) >= 16 else "",
            "title": "", "category": "", "kind": "", "version": "", "app_ver": "", "fw": ""}
    if not 0 < count < 10000:
        return info
    tbl = read(table, count * 32)
    entries = {}
    for i in range(count):
        eid, _fn, f1, _f2, off, size = struct.unpack(">IIIIII", tbl[i * 32:i * 32 + 24])
        entries[eid] = (off, size, f1)
    if 0x1000 in entries:
        off, size, f1 = entries[0x1000]
        if not f1 & 0x80000000 and 0 < size < 0x10000:
            try:
                s = parse_sfo(read(off, size))
                info.update(title=s.get("TITLE", ""), category=s.get("CATEGORY", ""),
                            version=s.get("VERSION", ""), app_ver=s.get("APP_VER", ""),
                            fw=fmt_fw(s.get("SYSTEM_VER", 0)))
                info["kind"] = CATEGORY.get(info["category"], info["category"])
                if s.get("TITLE_ID"):
                    info["title_id"] = s["TITLE_ID"]
            except (ValueError, struct.error, IndexError, KeyError, UnicodeError):
                pass   # odd param.sfo: keep what we have. FTP/network errors go to the
                       # caller, which doesn't cache them (else the title stays blank)
    return info


def parse_local_pkg(path):
    with open(path, "rb") as f:
        def read(off, n):
            f.seek(off)
            return f.read(n)
        return parse_pkg(read)


def fw_check(pkg_fw):
    """Compare a package's required firmware with the console firmware in Settings."""
    console = C.tgt_cfg("ps4").get("firmware", "")
    need, have = fw_tuple(pkg_fw), fw_tuple(console)
    if not need or need == (0, 0):
        return {"status": "unknown", "text": "package does not state a firmware"}
    if not have:
        return {"status": "unknown", "text": f"needs {pkg_fw}; set your firmware in Settings to check"}
    if need > have:
        return {"status": "bad", "text": f"needs firmware {pkg_fw}, console is {console} (needs a backport)"}
    return {"status": "ok", "text": f"needs {pkg_fw}, console is {console}"}


# =============================================================================
# installed games
# =============================================================================
_games_cache_lock = threading.Lock()


def _games_cache():
    try:
        return C.read_json(DATA / "cache" / "games.json", {}, expect=dict)
    except Exception:
        return {}


def _save_games_cache(cache):
    C.atomic_write_json(DATA / "cache" / "games.json", cache)


def pkg_info_remote(ftp, path):
    return parse_pkg(lambda off, n: ftp_read_range(ftp, path, off, n))


@bp.get("/api/games")
def api_games():
    target = request.args.get("target", "ps4")
    # a fresh games list re-checks titles that had no icon (e.g. still installing)
    for marker in (DATA / "cache" / "icons").glob("*.none"):
        try:
            marker.unlink()
        except OSError:
            pass
    try:
        _c, ftp = open_ftp(target)
    except Exception as e:
        return err(e, 502)
    if target == "ps5":
        try:
            games = _ps5_games(ftp)
            return jsonify({"ok": True, "games": games, "total": sum(g["size"] for g in games)})
        except ftplib.all_errors as e:
            return err(f"FTP error: {e}", 502)
        finally:
            ftp_quit(ftp)
    try:
        apps = ftp_ls_safe(ftp, "/user/app")
        if apps is None:
            return err("could not list /user/app", 502)
        patches = {e["name"] for e in (ftp_ls_safe(ftp, "/user/patch") or []) if e["type"] == "dir"}
        homes = [e["name"] for e in (ftp_ls_safe(ftp, "/user/home") or []) if e["type"] == "dir"]
        saves = {}
        for h in homes:
            for e in ftp_ls_safe(ftp, f"/user/home/{h}/savedata") or []:
                saves.setdefault(e["name"], []).append(h)
        with _games_cache_lock:
            cache = _games_cache()
            games = []
            for a in sorted(e["name"] for e in apps if e["type"] == "dir"):
                files = {e["name"]: e for e in ftp_ls_safe(ftp, f"/user/app/{a}") or []}
                pkg = files.get("app.pkg")
                g = {"id": a, "size": pkg["size"] if pkg else 0, "patch_size": 0,
                     "title": "", "version": "", "kind": "", "fw": "", "patch_version": "",
                     "saves": saves.get(a, []), "content_id": ""}
                if pkg:
                    key = f"{a}:{pkg['size']}"
                    info = cache.get(key)
                    if not info:
                        try:
                            info = pkg_info_remote(ftp, f"/user/app/{a}/app.pkg")
                            cache[key] = info
                        except Exception as e:
                            info = {"title": "", "error": str(e)}
                    g.update(title=info.get("title", ""), version=info.get("app_ver") or info.get("version", ""),
                             kind=info.get("kind", ""), fw=info.get("fw", ""), content_id=info.get("content_id", ""))
                if a in patches:
                    pf = {e["name"]: e for e in ftp_ls_safe(ftp, f"/user/patch/{a}") or []}
                    pp = pf.get("patch.pkg")
                    if pp:
                        g["patch_size"] = pp["size"]
                        key = f"patch:{a}:{pp['size']}"
                        info = cache.get(key)
                        if not info:
                            try:
                                info = pkg_info_remote(ftp, f"/user/patch/{a}/patch.pkg")
                                cache[key] = info
                            except Exception:
                                info = {}
                        g["patch_version"] = info.get("app_ver") or info.get("version", "")
                        if info.get("title"):
                            g["title"] = info["title"]
                games.append(g)
            _save_games_cache(cache)
        games.sort(key=lambda g: (g["title"] or g["id"]).lower())
        return jsonify({"ok": True, "games": games,
                        "total": sum(g["size"] + g["patch_size"] for g in games)})
    except ftplib.all_errors as e:
        return err(f"FTP error: {e}", 502)
    finally:
        ftp_quit(ftp)


# ---- PS5 (etaHEN): PS5 games keep their name/version in /user/appmeta/<ID>/param.json,
# PS4 games on a PS5 in param.sfo; saves live in savedata_prospero (PS5) or
# savedata (PS4). Built from the documented layout; read-only.
def parse_param_json(blob):
    d = json.loads(blob.decode("utf-8-sig"))
    if not isinstance(d, dict):
        raise ValueError("param.json isn't an object")
    loc = d.get("localizedParameters")
    loc = loc if isinstance(loc, dict) else {}             # homebrew tools write odd files: never crash on them
    lang = loc.get("defaultLanguage")
    lang = lang if isinstance(lang, str) else "en-US"
    names = next((v for v in (loc.get(lang), loc.get("en-US"), *loc.values()) if isinstance(v, dict)), {})
    ver = str(d.get("contentVersion") or d.get("masterVersion") or "")
    m = re.match(r"^(\d+)\.(\d+)", ver)
    return {"title": str(names.get("titleName") or d.get("titleId") or "")[:120],
            "version": f"{int(m[1]):02d}.{m[2][:2]}" if m else ver[:12],
            "content_id": str(d.get("contentId") or "")[:48], "kind": "game"}


def _ps5_games(ftp):
    apps = ftp_ls_safe(ftp, "/user/app")
    if apps is None:
        raise ftplib.error_perm("550 could not list /user/app")
    saves = {}
    for h in [e["name"] for e in (ftp_ls_safe(ftp, "/user/home") or []) if e["type"] == "dir"]:
        for folder in ("savedata_prospero", "savedata"):
            for e in ftp_ls_safe(ftp, f"/user/home/{h}/{folder}") or []:
                if h not in saves.setdefault(e["name"], []):
                    saves[e["name"]].append(h)
    with _games_cache_lock:
        cache = _games_cache()
        games = []
        for a in sorted(e["name"] for e in apps if e["type"] == "dir" and SAFE_ID.match(e["name"])):
            files = ftp_ls_safe(ftp, f"/user/app/{a}") or []
            g = {"id": a, "size": sum(e["size"] for e in files if e["type"] == "file"), "patch_size": 0,
                 "title": "", "version": "", "kind": "", "fw": "", "patch_version": "",
                 "saves": saves.get(a, []), "content_id": ""}
            meta = {e["name"]: e for e in ftp_ls_safe(ftp, f"/user/appmeta/{a}") or []}
            for name in ("param.json", "param.sfo"):
                if name in meta and 0 < meta[name]["size"] < 512 * 1024:
                    key = f"ps5:{a}:{name}:{meta[name]['size']}"
                    info = cache.get(key)
                    if not info:
                        try:
                            blob = ftp_read_all(ftp, f"/user/appmeta/{a}/{name}")
                            if name == "param.json":
                                info = parse_param_json(blob)
                            else:
                                s = parse_sfo(blob)
                                info = {"title": s.get("TITLE", ""), "version": s.get("APP_VER") or s.get("VERSION", ""),
                                        "kind": CATEGORY.get(s.get("CATEGORY", ""), s.get("CATEGORY", "")), "content_id": ""}
                            cache[key] = info
                        except (ValueError, KeyError, TypeError, AttributeError, struct.error, UnicodeError):
                            info = {}            # one odd file: that title just shows its ID
                    g.update({k: v for k, v in info.items() if v})
                    break
            games.append(g)
        _save_games_cache(cache)
    games.sort(key=lambda g: (g["title"] or g["id"]).lower())
    return games


# The games grid asks for every icon at once; GoldHEN's FTP has only a few
# connection slots, so fetch uncached icons one at a time.
_icon_lock = threading.Semaphore(1)


@bp.get("/api/games/icon")
def api_game_icon():
    gid = request.args.get("id", "")
    if not re.fullmatch(r"[A-Z0-9]{9}", gid):
        return err("bad id")
    p = DATA / "cache" / "icons" / f"{gid}.png"
    none = p.with_suffix(".none")          # remembered "this title has no icon"
    refresh = bool(request.args.get("refresh"))
    try:
        # forget a miss after 10 minutes: the icon may appear once an install finishes
        if refresh or (none.exists() and time.time() - none.stat().st_mtime > 600):
            none.unlink(missing_ok=True)
    except OSError:
        pass
    if not refresh and none.exists():
        return err("no icon", 404)
    if not p.exists() or refresh:
        with _icon_lock:
            if refresh or not p.exists():      # another request may have fetched it meanwhile
                try:
                    _c, ftp = open_ftp(request.args.get("target", "ps4"))
                except Exception as e:
                    return err(e, 502)
                try:
                    blob = ftp_read_all(ftp, f"/user/appmeta/{gid}/icon0.png")
                    tmp = p.with_suffix(".tmp")
                    tmp.write_bytes(blob)
                    tmp.replace(p)
                except ftplib.error_perm:          # 550: the title really has no icon
                    none.touch()
                    return err("no icon", 404)
                except ftplib.all_errors as e:     # busy/timeout: try again next time
                    return err(f"icon not loaded: {e}", 502)
                finally:
                    ftp_quit(ftp)
    return send_file(p, mimetype="image/png", max_age=86400)


# =============================================================================
# package upload
# =============================================================================
_pkg_cache = {}


@bp.get("/api/pkg/local")
def api_pkg_local():
    """List .pkg files in the folders configured in Settings."""
    cfg = C.tgt_cfg("ps4")
    dirs = [d for d in cfg.get("pkg_dirs", []) if d]
    installed = request.args.get("installed", "")
    inst = {}
    for part in installed.split(","):
        if ":" in part:
            gid, ver = part.split(":", 1)
            inst[gid] = ver
    out = []
    for d in dirs:
        root = Path(d)
        if not root.is_dir():
            continue
        for dirpath, dirnames, filenames in os.walk(root):
            if len(Path(dirpath).relative_to(root).parts) >= 5:
                dirnames[:] = []
            for fn in filenames:
                if not fn.lower().endswith(".pkg"):
                    continue
                full = os.path.join(dirpath, fn)
                try:
                    st = os.stat(full)
                except OSError:
                    continue
                key = (full, st.st_size, int(st.st_mtime))
                info = _pkg_cache.get(key)
                if info is None:
                    try:
                        info = parse_local_pkg(full)
                    except Exception as e:
                        info = {"error": str(e)}
                    _pkg_cache[key] = info
                item = {"path": full, "name": fn, "size": st.st_size, **info}
                if info.get("fw"):
                    item["fw_check"] = fw_check(info["fw"])
                tid = info.get("title_id", "")
                if tid in inst:
                    item["installed_version"] = inst[tid]
                out.append(item)
    out.sort(key=lambda x: x["name"].lower())
    return jsonify({"ok": True, "dirs": dirs, "packages": out,
                    "firmware": cfg.get("firmware", "")})


@bp.post("/api/pkg/inspect")
def api_pkg_inspect():
    data = request.get_json(force=True, silent=True) or {}
    path = str(data.get("path", "")).strip().strip('"')
    if not path or not os.path.isfile(path):
        return err("file not found on this PC")
    try:
        info = parse_local_pkg(path)
    except Exception as e:
        return err(f"can't read package: {e}")
    info.update(path=path, name=os.path.basename(path), size=os.path.getsize(path))
    if info.get("fw"):
        info["fw_check"] = fw_check(info["fw"])
    return jsonify({"ok": True, "package": info})


def _remove_partial(ftp, dest, pending_reply=True):
    """Delete a half-uploaded file. The aborted STOR's final reply (426/451/226)
    is still waiting on the control connection, so read it first; otherwise
    DELE would read that stale reply as its own answer."""
    if pending_reply:
        try:
            ftp.sock.settimeout(10)
            ftp.voidresp()
        except Exception:
            pass
    try:
        ftp.delete(dest)
        return True
    except Exception:
        return False


@bp.post("/api/pkg/upload")
def api_pkg_upload():
    """Stream a local .pkg to the console over FTP, reporting progress as NDJSON."""
    data = request.get_json(force=True, silent=True) or {}
    path = str(data.get("path", "")).strip().strip('"')
    dest_dir = str(data.get("dest", "/data/pkg")).rstrip("/") or "/data/pkg"
    force = bool(data.get("force"))
    target = data.get("target", "ps4")
    if not path or not os.path.isfile(path):
        return err("file not found on this PC")
    name = os.path.basename(path)
    total = os.path.getsize(path)
    try:
        _c, ftp = open_ftp(target)
    except Exception as e:
        return err(e, 502)
    dest = f"{dest_dir}/{name}"
    try:
        try:
            ftp.mkd(dest_dir)
        except ftplib.all_errors:
            pass
        existing = next((e for e in ftp_ls_safe(ftp, dest_dir) or [] if e["name"] == name), None)
    except ftplib.all_errors as e:
        ftp_quit(ftp)
        return err(f"FTP error: {e}", 502)
    if existing and existing["size"] == total and not force:
        ftp_quit(ftp)
        return jsonify({"ok": True, "skipped": True, "dest": dest,
                        "message": "already on the console (same size)"})

    state = {"started": False, "reply_read": False, "finished": False}

    def gen():
        sent = 0
        t0 = last = time.time()
        try:
            ftp.voidcmd("TYPE I")
            conn = ftp.transfercmd(f"STOR {dest}")
            state["started"] = True
            with open(path, "rb") as f:
                try:
                    while True:
                        block = f.read(1 << 20)
                        if not block:
                            break
                        conn.sendall(block)
                        sent += len(block)
                        now = time.time()
                        if now - last >= 0.5:
                            last = now
                            yield jl({"progress": {"sent": sent, "total": total,
                                                   "speed": sent / max(now - t0, 0.001)}})
                finally:
                    conn.close()
            state["reply_read"] = True
            ftp.voidresp()
            remote = ftp.size(dest)
            done_ok = remote == total
            state["finished"] = done_ok
            secs = round(time.time() - t0, 1)
            log_event("package", f"uploaded {name} to {dest}" + ("" if done_ok else " (size mismatch)"),
                      ok=done_ok)
            yield jl({"done": {"ok": done_ok, "dest": dest, "sent": sent, "remote_size": remote,
                               "total": total, "secs": secs}})
        except GeneratorExit:
            if state["finished"]:
                raise                     # browser left after a complete, verified upload: keep it
            # client pressed Cancel: remove the partial file
            gone = _remove_partial(ftp, dest, pending_reply=not state["reply_read"])
            log_event("package", f"upload of {name} cancelled"
                      + ("" if gone else f"; the partial file {dest} could not be removed"), ok=False)
            raise
        except Exception as e:
            if state["started"] and not state["finished"]:
                _remove_partial(ftp, dest, pending_reply=not state["reply_read"])
            log_event("package", f"upload of {name} failed: {e}", ok=False)
            yield jl({"done": {"ok": False, "error": str(e), "sent": sent, "total": total}})
        finally:
            ftp_quit(ftp)

    resp = ndjson(gen())
    resp.call_on_close(lambda: ftp.close())   # browser left before the upload started
    return resp


@bp.get("/api/pkg/remote")
def api_pkg_remote():
    """Packages already sitting in /data/pkg on the console."""
    try:
        _c, ftp = open_ftp(request.args.get("target", "ps4"))
    except Exception as e:
        return err(e, 502)
    try:
        ents = ftp_ls_safe(ftp, "/data/pkg") or []
        return jsonify({"ok": True, "files": [e for e in ents if e["type"] == "file"]})
    finally:
        ftp_quit(ftp)


# =============================================================================
# save backup / restore
# =============================================================================
SAFE_ID = re.compile(r"^[A-Za-z0-9_]{4,16}$")
SAFE_UID = re.compile(r"^[0-9a-f]{8}$")


def _usernames(ftp):
    names = {}
    for e in ftp_ls_safe(ftp, "/user/home") or []:
        if e["type"] != "dir" or not SAFE_UID.match(e["name"]):
            continue
        try:
            raw = ftp_read_range(ftp, f"/user/home/{e['name']}/username.dat", 0, 64)
            names[e["name"]] = raw.split(b"\0", 1)[0].decode("utf-8", "replace") or e["name"]
        except ftplib.all_errors:
            names[e["name"]] = e["name"]
    return names


def _ftp_tree(ftp, root):
    """[(relpath, size)] for every file under root. A root that doesn't exist
    (550) is empty; any other failure raises, because backups and restores
    use this list: silently skipping a folder would drop those save files."""
    out = []
    stack = [""]
    while stack:
        rel = stack.pop()
        try:
            ents = ftp_ls(ftp, root + ("/" + rel if rel else ""))
        except ftplib.error_perm:
            if rel:
                raise                      # a subfolder we just saw can't be listed
            return []                      # no such folder: nothing saved yet
        for e in ents:
            r = f"{rel}/{e['name']}" if rel else e["name"]
            if e["type"] == "dir":
                stack.append(r)
            elif e["type"] == "file":
                out.append((r, e["size"]))
    return out


def _backup_dir(gid, uid):
    d = DATA / "backups" / gid / uid
    d.mkdir(parents=True, exist_ok=True)
    return d


def _list_backups(gid=None):
    out = []
    root = DATA / "backups"
    for z in root.glob("*/*/*.zip"):
        g, u = z.parent.parent.name, z.parent.name
        if gid and g != gid:
            continue
        meta = {}
        try:
            with zipfile.ZipFile(z) as zf:
                if "backup.json" in zf.namelist():
                    meta = json.loads(zf.read("backup.json"))
        except Exception:
            meta = {"broken": True}
        out.append({"file": f"{g}/{u}/{z.name}", "id": g, "uid": u, "size": z.stat().st_size,
                    "created": meta.get("created") or datetime.fromtimestamp(z.stat().st_mtime).isoformat(timespec="seconds"),
                    "user": meta.get("user", u), "title": meta.get("title", ""),
                    "files": len(meta.get("files", [])), "note": meta.get("note", ""),
                    "auto": meta.get("auto", False)})
    out.sort(key=lambda b: b["created"], reverse=True)
    return out


def _resolve_backup(rel):
    p = (DATA / "backups" / rel).resolve()
    root = (DATA / "backups").resolve()
    if root not in p.parents or p.suffix != ".zip" or not p.is_file():
        raise ValueError("backup not found")
    return p


def do_backup(ftp, gid, uid, user="", title="", note="", auto=False, tag=None):
    base = f"/user/home/{uid}"
    files = [("savedata/" + r, s) for r, s in _ftp_tree(ftp, f"{base}/savedata/{gid}")]
    files += [("savedata_meta/" + r, s) for r, s in _ftp_tree(ftp, f"{base}/savedata_meta/user/{gid}")]
    files += [("savedata_prospero/" + r, s) for r, s in _ftp_tree(ftp, f"{base}/savedata_prospero/{gid}")]   # PS5
    if not files:
        raise ValueError(f"no save files for {gid} under user {user or uid}")
    ts = datetime.now().strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:4]
    suffix = f"_{tag}" if tag else ("_auto" if auto else "")
    path = _backup_dir(gid, uid) / f"{gid}_{ts}{suffix}.zip"
    remote = {"savedata": f"{base}/savedata/{gid}", "savedata_meta": f"{base}/savedata_meta/user/{gid}",
              "savedata_prospero": f"{base}/savedata_prospero/{gid}"}
    # write to a temp name and rename only when complete: a backup cut short by an
    # FTP drop must never look like a real backup (restoring it would delete saves)
    tmp = path.with_suffix(".part")
    try:
        with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as zf:
            for rel, size in files:
                top, sub = rel.split("/", 1)
                blob = ftp_read_all(ftp, f"{remote[top]}/{sub}")
                if len(blob) != size:
                    raise ftplib.error_reply(f"{rel}: read {len(blob)} of {size} bytes")
                zf.writestr(rel, blob)
            zf.writestr("backup.json", json.dumps({
                "id": gid, "uid": uid, "user": user, "title": title, "note": note, "auto": auto,
                "created": datetime.now().isoformat(timespec="seconds"),
                "files": [{"path": r, "size": s} for r, s in files]}, indent=1))
        tmp.replace(path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    return path, files


@bp.get("/api/saves")
def api_saves():
    gid = request.args.get("id", "")
    if not SAFE_ID.match(gid):
        return err("bad title id")
    try:
        _c, ftp = open_ftp(request.args.get("target", "ps4"))
    except Exception as e:
        return err(e, 502)
    try:
        users = []
        for uid, name in _usernames(ftp).items():
            ents = ftp_ls_safe(ftp, f"/user/home/{uid}/savedata/{gid}")
            if ents is None:              # a PS5 game: its saves are in savedata_prospero
                ents = ftp_ls_safe(ftp, f"/user/home/{uid}/savedata_prospero/{gid}")
            if ents is None:
                continue
            files = [e for e in ents if e["type"] == "file"]
            saves = sorted({e["name"][6:] for e in files if e["name"].startswith("sdimg_")})
            users.append({"uid": uid, "user": name, "saves": saves,
                          "files": len(files), "size": sum(e["size"] for e in files)})
        return jsonify({"ok": True, "id": gid, "users": users, "backups": _list_backups(gid)})
    except ftplib.all_errors as e:
        return err(f"FTP error: {e}", 502)
    finally:
        ftp_quit(ftp)


@bp.get("/api/saves/backups")
def api_saves_backups():
    return jsonify({"ok": True, "backups": _list_backups(request.args.get("id") or None)})


# One save operation at a time: a backup taken while a restore is rewriting
# the same save would mix old and new files and still look complete.
SAVE_LOCK = threading.Lock()


def _save_exclusive(fn):
    import functools

    @functools.wraps(fn)
    def wrapper(*a, **k):
        if not SAVE_LOCK.acquire(timeout=5):
            return err("another save backup or restore is running (maybe the automatic one). Try again in a minute.", 409)
        try:
            return fn(*a, **k)
        finally:
            SAVE_LOCK.release()
    return wrapper


@bp.post("/api/saves/backup")
@_save_exclusive
def api_saves_backup():
    data = request.get_json(force=True, silent=True) or {}
    gid, uid = str(data.get("id", "")), str(data.get("uid", ""))
    if not SAFE_ID.match(gid) or not SAFE_UID.match(uid):
        return err("bad title id or user")
    try:
        _c, ftp = open_ftp(data.get("target", "ps4"))
    except Exception as e:
        return err(e, 502)
    try:
        user = _usernames(ftp).get(uid, uid)
        path, files = do_backup(ftp, gid, uid, user=user, title=str(data.get("title", "")),
                                note=str(data.get("note", ""))[:200])
        log_event("save", f"backed up {gid} saves for {user} ({len(files)} files)")
        return jsonify({"ok": True, "file": str(path.relative_to(DATA / "backups")).replace("\\", "/"),
                        "files": len(files), "size": path.stat().st_size})
    except ValueError as e:
        return err(e, 404)
    except ftplib.all_errors as e:
        log_event("save", f"backup of {gid} failed: {e}", ok=False)
        return err(f"FTP error: {e}", 502)
    finally:
        ftp_quit(ftp)


@bp.post("/api/saves/backup-all")
def api_saves_backup_all():
    """Back up every game's saves for every user: one normal (restorable) backup
    per game and user, plus one zip that holds all of them. Streams progress."""
    target = (request.get_json(force=True, silent=True) or {}).get("target", "ps4")
    if not SAVE_LOCK.acquire(timeout=5):
        return err("another save backup or restore is running (maybe the automatic one). Try again in a minute.", 409)
    try:
        conn = list(open_ftp(target))
    except Exception as e:
        SAVE_LOCK.release()
        return err(e, 502)
    released = []

    def release():
        if not released:
            released.append(1)
            ftp_quit(conn[1])
            SAVE_LOCK.release()

    def gen():
        made, failed = [], []
        stamp = datetime.now().strftime("%Y-%m-%d %H:%M")
        try:
            jobs, seen = [], set()
            for uid, name in _usernames(conn[1]).items():
                for folder in ("savedata", "savedata_prospero"):
                    for e in ftp_ls_safe(conn[1], f"/user/home/{uid}/{folder}") or []:
                        if e["type"] == "dir" and SAFE_ID.match(e["name"]) and (e["name"], uid) not in seen:
                            seen.add((e["name"], uid))
                            jobs.append((e["name"], uid, name))
            titles = {}                                   # names from the games list cache, if it has them
            try:
                for k, v in _games_cache().items():
                    parts = k.split(":")
                    gid = parts[1] if parts[0] == "ps5" else (None if parts[0] == "patch" else parts[0])
                    if gid and isinstance(v, dict) and v.get("title"):
                        titles[gid] = v["title"]
            except Exception:
                pass
            yield jl({"total": len(jobs)})
            for i, (gid, uid, name) in enumerate(jobs):
                msg = {"done": i + 1, "id": gid, "user": name}
                try:
                    path, files = do_backup(conn[1], gid, uid, user=name, title=titles.get(gid, ""),
                                            note=f"backup of all saves, {stamp}", tag="all")
                    made.append(path)
                    msg["files"] = len(files)
                except ValueError:
                    msg["skipped"] = "no save files"
                except ftplib.all_errors as e:
                    failed.append(f"{gid}/{name}")
                    msg["error"] = str(e)
                    try:                                  # the connection may be broken: start a fresh one
                        ftp_quit(conn[1])
                        conn[:] = open_ftp(target)
                    except Exception as e2:
                        yield jl(msg)
                        yield jl({"error": f"lost the FTP connection: {e2}", "fatal": True})
                        return
                yield jl(msg)
            bundle = ""
            if made:
                d = DATA / "backups" / "_all"
                d.mkdir(parents=True, exist_ok=True)
                out = d / f"all-saves_{datetime.now():%Y%m%d-%H%M%S}.zip"
                tmp = out.with_suffix(".part")
                try:
                    with zipfile.ZipFile(tmp, "w", zipfile.ZIP_STORED) as zf:   # already compressed
                        for p in made:
                            zf.write(p, p.relative_to(DATA / "backups").as_posix())
                    tmp.replace(out)
                finally:
                    tmp.unlink(missing_ok=True)
                bundle = out.relative_to(DATA / "backups").as_posix()
            log_event("save", f"backed up all saves: {len(made)} game(s)" + (f", {len(failed)} failed" if failed else ""),
                      ok=not failed)
            notify_user("Save backup finished", f"{len(made)} game(s) backed up" + (f", {len(failed)} failed" if failed else ""))
            yield jl({"finished": True, "count": len(made), "failed": failed, "bundle": bundle})
        finally:
            release()

    resp = ndjson(gen())
    resp.call_on_close(release)
    return resp


@bp.get("/api/saves/download")
def api_saves_download():
    try:
        p = _resolve_backup(request.args.get("file", ""))
    except ValueError as e:
        return err(e, 404)
    return send_file(p, as_attachment=True, download_name=p.name)


@bp.post("/api/saves/delete")
def api_saves_delete():
    data = request.get_json(force=True, silent=True) or {}
    try:
        p = _resolve_backup(str(data.get("file", "")))
    except ValueError as e:
        return err(e, 404)
    p.unlink()
    return jsonify({"ok": True})


@bp.post("/api/saves/restore")
@_save_exclusive
def api_saves_restore():
    """Put a backup back on the console. Backs up the current saves first."""
    data = request.get_json(force=True, silent=True) or {}
    if data.get("target", "ps4") != "ps4":
        return err("restoring saves to a PS5 isn't supported yet (it hasn't been tested on a real PS5). "
                   "Your backups are kept and can be downloaded.")
    try:
        p = _resolve_backup(str(data.get("file", "")))
    except ValueError as e:
        return err(e, 404)
    gid, uid = p.parent.parent.name, p.parent.name
    if not SAFE_ID.match(gid) or not SAFE_UID.match(uid):
        return err("bad backup location")
    try:
        _c, ftp = open_ftp(data.get("target", "ps4"))
    except Exception as e:
        return err(e, 502)
    base = f"/user/home/{uid}"
    remote = {"savedata": f"{base}/savedata/{gid}", "savedata_meta": f"{base}/savedata_meta/user/{gid}"}
    safety = None
    try:
        user = _usernames(ftp).get(uid, uid)
        try:
            safety, _ = do_backup(ftp, gid, uid, user=user, note="automatic, before restore", auto=True)
        except ValueError:
            safety = None            # nothing on the console yet
        # what is on the console now, so files the backup doesn't have can be
        # removed afterwards (a restore replaces the save, it doesn't merge)
        existing = {f"{remote[top]}/{rel}"
                    for top in remote for rel, _s in _ftp_tree(ftp, remote[top])}
        written, removed, restored = 0, 0, set()
        with zipfile.ZipFile(p) as zf:
            # only complete backups (they end with backup.json) may replace a save
            try:
                meta = json.loads(zf.read("backup.json"))
            except (KeyError, ValueError):
                raise ValueError("this backup is incomplete (no backup.json), so it can't be restored")
            listed = {f["path"]: f["size"] for f in meta.get("files", [])}
            if any(p.startswith("savedata_prospero/") for p in listed):
                raise ValueError("restoring PS5 saves isn't supported yet (backups are kept, and you can "
                                 "download them). PS4 saves restore normally.")
            for name, size in listed.items():
                try:
                    if zf.getinfo(name).file_size != size:
                        raise KeyError
                except KeyError:
                    raise ValueError(f"this backup is damaged ({name} is missing or the wrong size)")
            if zf.testzip() is not None:
                raise ValueError("this backup is damaged (bad checksum)")
            for name in zf.namelist():
                if name == "backup.json" or name.endswith("/"):
                    continue
                top, _, sub = name.partition("/")
                if top not in remote or not sub or ".." in sub.split("/"):
                    continue
                dest = f"{remote[top]}/{sub}"
                restored.add(dest)
                parent = dest.rsplit("/", 1)[0]
                # create missing folders
                acc = ""
                for part in parent.strip("/").split("/"):
                    acc += "/" + part
                    try:
                        ftp.mkd(acc)
                    except ftplib.all_errors:
                        pass
                with zf.open(name) as src:
                    ftp.storbinary(f"STOR {dest}", src)
                want = zf.getinfo(name).file_size
                try:
                    got = ftp.size(dest)
                except ftplib.all_errors:
                    got = None           # server without SIZE: trust the upload
                if got is not None and got != want:
                    raise ftplib.error_reply(f"{dest}: wrote {got} of {want} bytes")
                written += 1
        if not restored:
            raise ValueError("the backup has no save files")
        # only after every file went up: drop files the backup doesn't contain
        for extra in sorted(existing - restored):
            ftp.delete(extra)
            removed += 1
        log_event("save", f"restored {gid} saves for {user} from {p.name} "
                          f"({written} files written, {removed} removed)")
        return jsonify({"ok": True, "written": written, "removed": removed,
                        "safety_backup": str(safety.relative_to(DATA / "backups")).replace("\\", "/") if safety else None})
    except ValueError as e:
        return err(e, 400)
    except zipfile.BadZipFile:
        return err("this backup file is damaged and can't be opened", 400)
    except ftplib.all_errors as e:
        log_event("save", f"restore of {gid} failed: {e}", ok=False)
        tip = f" Your saves from before the restore are in {safety.name}." if safety else ""
        return err(f"FTP error during restore: {e}. Close the game and try again.{tip}", 502)
    finally:
        ftp_quit(ftp)


# =============================================================================
# payload favourites + auto-send watcher
# =============================================================================
_fav_lock = threading.Lock()


def _favs_path():
    return DATA / "payloads.json"


def read_favs():
    # no blanket except here: a read error must not look like an empty list,
    # or the next save would overwrite every favourite
    return C.read_json(_favs_path(), [], expect=list)


def write_favs(items):
    C.atomic_write_json(_favs_path(), items)


def _store_payload(name, blob):
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", name)[:80] or "payload.bin"
    fid = uuid.uuid4().hex[:10]
    (DATA / "payloads" / f"{fid}_{safe}").write_bytes(blob)
    return {"id": fid, "name": name, "file": f"{fid}_{safe}", "size": len(blob),
            "added": datetime.now().isoformat(timespec="seconds"), "auto": False,
            "skip_port": 744 if "ps4debug" in name.lower() else 0}


@bp.get("/api/payloads")
def api_payloads():
    return jsonify({"ok": True, "items": read_favs(), "watch": WATCH.state()})


# =============================================================================
# tools directory: tools.json (shipped list) + data/tools_custom.json (yours)
# =============================================================================
TOOL_TYPES = ("payload", "app", "web", "pc")
_tools_lock = threading.Lock()


def _clean_tool(t):
    url = str(t.get("url", "")).strip()
    if not re.match(r"^https?://", url, re.I):
        url = ""                         # only plain web links are ever rendered
    typ = str(t.get("type", "")).strip().lower()
    return {"name": str(t.get("name", "")).strip()[:80], "type": typ if typ in TOOL_TYPES else "pc",
            "desc": str(t.get("desc", "")).strip()[:200], "url": url}


def _read_custom_tools():
    return C.read_json(DATA / "tools_custom.json", {}, expect=dict)


@bp.get("/api/tools")
def api_tools():
    target = request.args.get("target", "ps4")
    if target not in ("ps4", "ps5"):
        return err("unknown target")
    try:
        shipped = json.loads((Path(C.APP_DIR) / "tools.json").read_text(encoding="utf-8")).get(target, [])
    except Exception as e:
        return err(f"tools.json could not be read: {e}", 500)
    out = [{**_clean_tool(t), "custom": False} for t in shipped if t.get("name")]
    for t in _read_custom_tools().get(target, []):
        out.append({**_clean_tool(t), "custom": True, "id": t.get("id", "")})
    return jsonify({"ok": True, "target": target, "tools": out})


@bp.post("/api/tools/add")
def api_tools_add():
    data = request.get_json(force=True, silent=True) or {}
    target = data.get("target", "ps4")
    if target not in ("ps4", "ps5"):
        return err("unknown target")
    t = _clean_tool(data)
    if not t["name"]:
        return err("give the tool a name")
    if str(data.get("url", "")).strip() and not t["url"]:
        return err("the link must start with http:// or https://")
    t["id"] = uuid.uuid4().hex[:10]
    with _tools_lock:
        d = _read_custom_tools()
        d.setdefault(target, []).append(t)
        C.atomic_write_json(DATA / "tools_custom.json", d)
    return jsonify({"ok": True, "tool": t})


@bp.post("/api/tools/delete")
def api_tools_delete():
    data = request.get_json(force=True, silent=True) or {}
    tid = str(data.get("id", ""))
    with _tools_lock:
        d = _read_custom_tools()
        for tgt in list(d):
            d[tgt] = [t for t in d[tgt] if t.get("id") != tid]
        C.atomic_write_json(DATA / "tools_custom.json", d)
    return jsonify({"ok": True})


# =============================================================================
# console discovery + first-run setup
# =============================================================================
# Only services that tolerate a quick connect are probed. Payload loaders
# (9090, 9020, 9021) are never touched: a binloader takes the first connection
# as a payload, so probing it would waste or break the next send.
DISCOVER_PORTS = {2121: "GoldHEN FTP", 1337: "etaHEN FTP", 744: "PS4Debug"}


LOADER_PORTS = {9090, 9020, 9021}             # binloaders: never connect except to send


def _usable(ip):
    try:
        a = ipaddress.ip_address(ip)
    except ValueError:
        return False
    return a.version == 4 and a.is_private and not a.is_loopback and not a.is_link_local


def _local_ipv4s():
    """(main, others): the address of the adapter with the default route, and the
    other private adapters (Hyper-V/WSL/VirtualBox/VPN), which are only scanned
    when nothing is found on the main one."""
    main = None
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("10.255.255.255", 1))       # no packet is sent; picks the LAN interface
        main = s.getsockname()[0]
        s.close()
    except OSError:
        pass
    others = set()
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            others.add(info[4][0])
    except OSError:
        pass
    main = main if main and _usable(main) else None
    others = sorted(ip for ip in others if _usable(ip) and ip != main)
    if not main and others:
        main = others.pop(0)
    return main, others


def _probe(ip, port, timeout=0.4):
    try:
        with socket.create_connection((ip, port), timeout=timeout) as s:
            banner = ""
            if port in (2121, 1337):              # FTP: read the greeting, then quit politely
                s.settimeout(1.0)
                try:
                    banner = s.recv(200).decode("utf-8", "replace").strip().splitlines()[0][:80]
                    s.sendall(b"QUIT\r\n")
                except (OSError, IndexError):
                    pass
            return True, banner
    except OSError:
        return False, ""


def _scan(hosts):
    jobs = [(h, p) for h in sorted(hosts) for p in DISCOVER_PORTS]
    found = {}
    if not jobs:
        return found
    with concurrent.futures.ThreadPoolExecutor(max_workers=128) as ex:
        for (h, p), (ok, banner) in zip(jobs, ex.map(lambda hp: _probe(*hp), jobs)):
            if ok:
                d = found.setdefault(h, {"ip": h, "ports": {}, "banner": ""})
                d["ports"][p] = DISCOVER_PORTS[p]
                if banner and not d["banner"]:
                    d["banner"] = banner
    return found


def _guess(ports, banner):
    b = banner.lower()
    if 744 in ports or "goldhen" in b:
        return "ps4"                     # PS4Debug and GoldHEN only exist on PS4
    if "ps5" in b or "etahen" in b or "ftpsrv" in b:
        return "ps5"
    return ""                            # e.g. plain FTP on 2121: could be either


def discover_consoles(extra_ips=()):
    """Scan this PC's network (/24 of the main adapter) for consoles running
    homebrew services. Other adapters are only tried if nothing was found."""
    main, others = _local_ipv4s()
    extra = {ip for ip in extra_ips if _usable(ip)}

    def net_hosts(ip):
        return {str(h) for h in ipaddress.ip_network(ip + "/24", strict=False).hosts()}

    mine = {main, *others} - {None}
    scanned = [main] if main else []
    found = _scan(((net_hosts(main) if main else set()) | extra) - mine)
    if not found and others:
        scanned += others
        found = _scan(set().union(*(net_hosts(o) for o in others)) - mine - extra)
    out = []
    for d in found.values():
        ports = d["ports"]
        out.append({**d, "ports": {str(k): v for k, v in sorted(ports.items())},
                    "guess": _guess(ports, d["banner"]),
                    "ftp_port": 2121 if 2121 in ports else 1337 if 1337 in ports else None})
    out.sort(key=lambda d: ipaddress.ip_address(d["ip"]))
    return scanned, out


@bp.get("/api/discover")
def api_discover():
    t0 = time.time()
    extra = []
    for t in ("ps4", "ps5"):
        try:
            extra.append(C.tgt_cfg(t)["ip"])      # also check the saved IPs, any subnet
        except Exception:
            pass
    mine, found = discover_consoles([i for i in extra if i])
    return jsonify({"ok": True, "networks": [m.rsplit(".", 1)[0] + ".0/24" for m in mine],
                    "consoles": found, "secs": round(time.time() - t0, 1)})


@bp.post("/api/setup/test")
def api_setup_test():
    """Check an IP/ports before saving them (never touches the payload loader)."""
    data = request.get_json(force=True, silent=True) or {}
    ip = str(data.get("ip", "")).strip()
    try:
        ipaddress.ip_address(ip)
    except ValueError:
        return err("enter an IP address like 192.168.1.20")
    blocked = set(LOADER_PORTS)
    for t in ("ps4", "ps5"):
        try:
            blocked.add(int(C.tgt_cfg(t).get("payload_port") or 0))
        except Exception:
            pass
    res = {}
    for key in ("ftp_port", "ps4debug_port"):
        try:
            port = int(data.get(key) or 0)
        except (TypeError, ValueError):
            port = 0
        if port and port in blocked:
            return err(f"port {port} is a payload loader port, not FTP. Testing it would "
                       f"send it an empty payload. FTP is usually 2121 (GoldHEN) or 1337 (etaHEN).")
        if not 0 <= port <= 65535:
            return err(f"port {port} is out of range")
        if port:
            ok, banner = _probe(ip, port, timeout=2)
            res[key] = {"port": port, "open": ok, "banner": banner}
    return jsonify({"ok": True, "ip": ip, "ping": ping(ip), "ports": res})


# =============================================================================
# update check (GitHub releases)
# =============================================================================
_update = {"at": 0, "data": None}
_update_lock = threading.Lock()
UPDATE_EVERY = 6 * 3600


UPDATE_RETRY = 30 * 60          # after a failed check (offline, rate limited)


def _vtuple(v):
    """'1.3.0' -> (1, 3, 0, 1); '1.3.0-beta2' -> (1, 3, 0, 0): a pre-release sorts
    before the final release of the same number."""
    m = re.match(r"\s*v?(\d+)(?:\.(\d+))?(?:\.(\d+))?(.*)", str(v or ""))
    if not m:
        return (0, 0, 0, 0)
    nums = tuple(int(x or 0) for x in m.groups()[:3])
    return nums + (0 if m.group(4).strip() else 1,)


@bp.get("/api/update")
def api_update():
    cfg = C.load_config()
    if not cfg.get("app", {}).get("check_updates", True):
        return jsonify({"ok": True, "enabled": False, "current": C.VERSION})
    force = request.args.get("force") == "1"
    with _update_lock:
        age = time.time() - _update["at"]
        due = age > (UPDATE_EVERY if _update["data"] else UPDATE_RETRY)
        if force or due:
            _update["at"] = time.time()          # also after a failure: don't retry on every page load
            try:
                req = urllib.request.Request(
                    f"https://api.github.com/repos/{C.REPO}/releases/latest",
                    headers={"Accept": "application/vnd.github+json",
                             "User-Agent": "ps-homebrew-dashboard"})
                with urllib.request.urlopen(req, timeout=6) as r:
                    rel = json.loads(r.read().decode("utf-8"))
                if not isinstance(rel, dict):
                    raise ValueError("unexpected reply")
                _update["data"] = {"latest": str(rel.get("tag_name") or "").lstrip("v"),
                                   "url": str(rel.get("html_url") or "")}
                _update["error"] = None
            except Exception as e:
                _update["error"] = f"couldn't reach GitHub: {e}"
        if not _update["data"]:
            return jsonify({"ok": False, "enabled": True, "current": C.VERSION,
                            "error": _update.get("error") or "not checked yet"})
        d = dict(_update["data"])
    newer = bool(d["latest"]) and _vtuple(d["latest"]) > _vtuple(C.VERSION)
    url = d["url"] if d["url"].startswith(f"https://github.com/{C.REPO}/") else f"https://github.com/{C.REPO}/releases/latest"
    return jsonify({"ok": True, "enabled": True, "current": C.VERSION, "latest": d["latest"],
                    "newer": newer, "url": url, "installable": _can_self_update()})


def _can_self_update():
    import sys
    return bool(getattr(sys, "frozen", False)) and os.name == "nt"


_self_update_lock = threading.Lock()
_STOPPING = threading.Event()           # set just before a self-update closes this process


def _refuse_while_stopping():
    if _STOPPING.is_set() and request.method not in ("GET", "HEAD", "OPTIONS"):
        return err("the dashboard is restarting for an update; try again in a few seconds", 503)
    return None


class _HttpsOnlyRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not newurl.startswith("https://"):
            raise ValueError("the download was redirected away from HTTPS; stopped")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _update_blocker():
    """Why the dashboard can't restart right now ("" = it can)."""
    import lifetime
    import store
    import ghextras
    if FREEZER.items or SAVE_LOCK.locked() or WATCH.busy:
        return ("something is running (frozen values, a save backup/restore or an auto-send). "
                "Let it finish, then update.")
    busy = [r["path"] for r in lifetime.open_requests() if r["path"] != "/api/update/install"]
    if busy or store._dl_lock.locked() or ghextras._dl_lock.locked():
        return ("a transfer is still running (" + (", ".join(sorted(set(busy))) or "a download") +
                "). Let it finish or close that page, then update.")
    return ""


def _sha256_file(path):
    import hashlib
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _download_exe(url, tmp, dest, size, want):
    import hashlib
    h, got = hashlib.sha256(), 0
    try:
        opener = urllib.request.build_opener(_HttpsOnlyRedirects)
        with opener.open(urllib.request.Request(url, headers={"User-Agent": "ps-homebrew-dashboard"}),
                         timeout=30) as r, open(tmp, "wb") as f:
            while True:
                chunk = r.read(1 << 20)
                if not chunk:
                    break
                if got == 0 and not chunk.startswith(b"MZ"):
                    raise ValueError("the download isn't a Windows program")
                got += len(chunk)
                if got > 500 * 1024 * 1024:
                    raise ValueError("the download is unexpectedly large")
                h.update(chunk)
                f.write(chunk)
        if got != size:
            raise ValueError(f"the download is incomplete ({got} of {size} bytes)")
        if h.hexdigest() != want:
            raise ValueError("the download doesn't match GitHub's checksum")
        tmp.replace(dest)
    finally:
        tmp.unlink(missing_ok=True)


@bp.post("/api/update/install")
def api_update_install():
    """Windows .exe only: download the newest release's .exe next to this one,
    check its size and SHA-256 (from GitHub), start it, and close this one.
    The old .exe is kept; settings and data are shared (same folder)."""
    import sys
    if not _can_self_update():
        return err("One-click update works in the Windows .exe. Running from source: download the new "
                   "zip from the release page (or git pull).")
    busy = _update_blocker()
    if busy:
        return err(busy, 409)
    if not _self_update_lock.acquire(blocking=False):
        return err("an update is already being downloaded", 409)
    keep_lock = False
    try:
        req = urllib.request.Request(f"https://api.github.com/repos/{C.REPO}/releases/latest",
                                     headers={"Accept": "application/vnd.github+json",
                                              "User-Agent": "ps-homebrew-dashboard"})
        with urllib.request.urlopen(req, timeout=15) as r:
            rel = json.loads(r.read().decode("utf-8"))
        latest = str(rel.get("tag_name") or "").lstrip("v")
        if not latest or _vtuple(latest) <= _vtuple(C.VERSION):
            return err("you already have the latest version")
        if not re.fullmatch(r"\d+(\.\d+){1,3}", latest):
            return err("unexpected release name")
        name = f"PS-Homebrew-Dashboard-v{latest}.exe"
        asset = next((a for a in rel.get("assets") or [] if isinstance(a, dict) and a.get("name") == name), None)
        url = str((asset or {}).get("browser_download_url") or "")
        if not asset or not url.startswith(f"https://github.com/{C.REPO}/releases/download/"):
            return err(f"the release has no {name}; download it from the release page instead", 404)
        size = int(asset.get("size") or 0)
        digest = str(asset.get("digest") or "")
        if not re.fullmatch(r"sha256:[0-9a-fA-F]{64}", digest) or not size:
            return err("GitHub gives no checksum for this download, so it isn't installed automatically. "
                       "Download it from the release page instead.", 502)
        exe_dir = Path(sys.executable).resolve().parent
        dest = exe_dir / name
        tmp = exe_dir / (name + ".part")
        want = digest[7:].lower()
        if not (dest.is_file() and dest.stat().st_size == size and _sha256_file(dest) == want):
            _download_exe(url, tmp, dest, size, want)    # (an earlier try may have it already)
        busy = _update_blocker()                       # something may have started meanwhile
        if busy:
            return err(busy + " (the new version is downloaded; press Install update again)", 409)
        # from here on nothing new may start: hold the job locks until the exit and
        # refuse every other change (see _refuse_while_stopping)
        import store
        import ghextras
        held = []
        for lk in (SAVE_LOCK, store._dl_lock, ghextras._dl_lock):
            if not lk.acquire(blocking=False):
                for x in held:
                    x.release()
                return err("a job just started; press Install update again when it's done", 409)
            held.append(lk)
        _STOPPING.set()
        # start the new version once this one has let go of the port; the path goes
        # in an environment variable, so no quoting can turn it into a command
        import base64
        import subprocess
        try:
            script = "Start-Sleep -Seconds 3; Start-Process -FilePath $env:PSHD_NEW -ArgumentList '--no-browser'"
            env = dict(os.environ, PSHD_NEW=str(dest))
            subprocess.Popen(["powershell", "-NoProfile", "-WindowStyle", "Hidden", "-EncodedCommand",
                              base64.b64encode(script.encode("utf-16-le")).decode()],
                             env=env, close_fds=True,
                             creationflags=subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP)
        except BaseException:
            _STOPPING.clear()
            for x in held:
                x.release()
            raise
        keep_lock = True                              # a second update can't start either
        threading.Timer(1.5, lambda: os._exit(0)).start()   # first: nothing below may stop the exit
        try:
            log_event("app", f"updating to v{latest} ({name}, sha256 {want[:16]}…)")
        except Exception:
            pass
        return jsonify({"ok": True, "version": latest, "file": str(dest), "checked": True})
    except Exception as e:
        return err(f"update failed: {e}", 502)
    finally:
        if not keep_lock:
            _self_update_lock.release()


@bp.post("/api/payloads/add")
def api_payloads_add():
    f = request.files.get("file")
    if f:
        name, blob = f.filename, f.read()
    else:
        data = request.get_json(force=True, silent=True) or {}
        path = str(data.get("path", "")).strip().strip('"')
        if not path or not os.path.isfile(path):
            return err("file not found on this PC")
        name, blob = os.path.basename(path), Path(path).read_bytes()
    if not blob:
        return err("empty file")
    if len(blob) > 64 * 1024 * 1024:
        return err("payloads over 64 MB are not supported")
    with _fav_lock:
        items = read_favs()
        item = _store_payload(name, blob)
        items.append(item)
        write_favs(items)
    return jsonify({"ok": True, "item": item})


@bp.post("/api/payloads/update")
def api_payloads_update():
    data = request.get_json(force=True, silent=True) or {}
    with _fav_lock:
        items = read_favs()
        for it in items:
            if it["id"] == data.get("id"):
                if "auto" in data:
                    it["auto"] = bool(data["auto"])
                if "skip_port" in data:
                    try:
                        it["skip_port"] = max(0, min(65535, int(data["skip_port"] or 0)))
                    except ValueError:
                        return err("skip port must be a number")
                if "name" in data and str(data["name"]).strip():
                    it["name"] = str(data["name"]).strip()[:80]
                write_favs(items)
                return jsonify({"ok": True, "item": it})
    return err("not found", 404)


@bp.post("/api/payloads/delete")
def api_payloads_delete():
    data = request.get_json(force=True, silent=True) or {}
    with _fav_lock:
        items = read_favs()
        keep = [i for i in items if i["id"] != data.get("id")]
        for i in items:
            if i["id"] == data.get("id"):
                try:
                    (DATA / "payloads" / i["file"]).unlink()
                except OSError:
                    pass
        write_favs(keep)
    return jsonify({"ok": True})


def send_favourite(item, wait=True, wait_timeout=60, reason="manual", target="ps4"):
    c = C.tgt_cfg(target)               # the console selected in the page (auto-send: PS4)
    try:
        blob = (DATA / "payloads" / item["file"]).read_bytes()
    except OSError:
        res = {"ok": False, "error": f"the saved file for {item['name']} is missing. Remove it and add it again"}
        log_event("payload", f"sending {item['name']} failed: file missing", ok=False)
        return res
    res = C.send_payload_blob(c["ip"], int(c["payload_port"]), blob, wait, wait_timeout)
    log_event("payload", f"sent {item['name']} ({len(blob)} bytes){' automatically' if reason == 'auto' else ''}"
              if res["ok"] else f"sending {item['name']} failed: {res['error']}", ok=res["ok"])
    return res


@bp.post("/api/payloads/send")
def api_payloads_send():
    data = request.get_json(force=True, silent=True) or {}
    item = next((i for i in read_favs() if i["id"] == data.get("id")), None)
    if not item:
        return err("not found", 404)
    target = data.get("target", "ps4")
    if target not in ("ps4", "ps5"):
        return err("unknown target")
    res = send_favourite(item, wait=bool(data.get("wait", True)),
                         wait_timeout=min(int(data.get("wait_timeout") or 60), 300), target=target)
    if not res["ok"]:
        return err(res["error"], 502)
    return jsonify({"ok": True, **res, "name": item["name"]})


def ping(ip, timeout_ms=800):
    try:
        out = subprocess.run(["ping", "-n", "1", "-w", str(timeout_ms), ip], capture_output=True,
                             text=True, timeout=5,
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        return "TTL=" in out.stdout.upper()
    except Exception:
        return False


class Watcher:
    """Pings the PS4; when it comes online, sends the payloads marked auto-send.

    The GoldHEN loader port is never probed (any connection to it is treated as a
    payload), so we only ping, then use the normal wait-and-send.
    """
    BOOT_DELAY = 20        # seconds after the console answers ping before sending

    def __init__(self):
        self.lock = threading.Lock()
        self.up = None
        self.since = None
        self.last = ""
        self.busy = False
        self._fire_lock = threading.Lock()
        self._thread = None

    def enabled(self):
        try:
            return bool(C.tgt_cfg("ps4").get("auto_send", False))
        except Exception:
            return False

    def state(self):
        return {"enabled": self.enabled(), "console_up": self.up, "since": self.since,
                "last": self.last, "busy": self.busy}

    def active(self):
        """Watch the console when auto-send or automatic save backups are on."""
        return self.enabled() or bool(AUTOBACKUP.games())

    def start(self):
        if self._thread is None:
            self._thread = threading.Thread(target=self.run, name="payload-watcher", daemon=True)
            self._thread.start()

    def run(self):
        while True:
            try:
                if self.active():
                    self.tick()
                else:
                    self.up = None
            except Exception as e:  # never let the watcher die
                self.last = f"watcher error: {e}"
            time.sleep(5)

    OFFLINE_AFTER = 3      # missed pings in a row (~15 s) before the console counts as off

    def tick(self):
        ip = C.tgt_cfg("ps4")["ip"]
        if ip != getattr(self, "ip", None):
            # another console was chosen (saved consoles): start over, as if the
            # dashboard had just started. Its first "online" is not a boot.
            self.ip, self.up, self.misses = ip, None, 0
        now_up = ping(ip)
        was_up = self.up
        if now_up:
            self.misses = 0
        else:
            self.misses = getattr(self, "misses", 0) + 1
            if was_up and self.misses < self.OFFLINE_AFTER:
                return     # one lost ping on Wi-Fi is not a reboot
        if now_up != was_up:
            self.up = now_up
            self.since = datetime.now().isoformat(timespec="seconds")
            if now_up and was_up is None:
                # first look after the dashboard (or the watcher) started: the
                # console was already on, so its payloads are probably loaded
                self.last = "console already online; auto-send runs on its next boot"
            elif now_up:
                self.last = "console came online"
                notify_user("PS4 is online", "Auto-send and automatic backups will start in a moment."
                            if (self.enabled() or AUTOBACKUP.games()) else "The console is back on the network.")
                threading.Thread(target=self.fire, daemon=True).start()
            elif was_up is not None:
                self.last = "console went offline"

    def fire(self):
        if not self._fire_lock.acquire(blocking=False):
            return                      # a send run is already in progress
        self.busy = True
        try:
            booted_ip = C.tgt_cfg("ps4")["ip"]
            time.sleep(self.BOOT_DELAY)
            c = C.tgt_cfg("ps4")
            if c["ip"] != booted_ip:
                self.last = "another console was chosen; auto-send skipped"
                return                  # never send to a console other than the one that booted
            for item in [i for i in read_favs() if i.get("auto")] if self.enabled() else []:
                if C.tgt_cfg("ps4")["ip"] != booted_ip:
                    self.last = "another console was chosen; auto-send stopped"
                    return
                port = int(item.get("skip_port") or 0)
                if port and C.probe_port(c["ip"], port):
                    self.last = f"{item['name']}: already running (port {port} open), skipped"
                    continue
                res = send_favourite(item, wait=True, wait_timeout=120, reason="auto")
                self.last = (f"auto-sent {item['name']}" if res["ok"]
                             else f"auto-send of {item['name']} failed: {res['error']}")
                notify_user("Payload sent" if res["ok"] else "Payload not sent", self.last)
                time.sleep(3)
            if AUTOBACKUP.games() and C.tgt_cfg("ps4")["ip"] == booted_ip:
                AUTOBACKUP.run("console started")
        finally:
            self.busy = False
            self._fire_lock.release()


class AutoBackup:
    """Backs up the saves of chosen games when the PS4 comes online (and on
    demand), keeping the newest `keep` copies per game and user. Scheduled
    backups are named *_sched.zip, so trimming never touches manual backups
    or the safety copies made before a restore."""
    FTP_WAIT = 180          # seconds to wait for GoldHEN's FTP after the console boots

    def __init__(self):
        self.lock = threading.Lock()          # one run at a time
        self.status = {"running": False, "last_run": "", "last_result": "", "results": []}

    def _path(self):
        return DATA / "autobackup.json"

    def settings(self):
        d = C.read_json(self._path(), {}, expect=dict)
        games = [g for g in d.get("games", []) if isinstance(g, str) and SAFE_ID.match(g)]
        try:
            keep = max(1, min(int(d.get("keep", 5)), 50))
        except (TypeError, ValueError):
            keep = 5
        return {"games": sorted(set(games)), "keep": keep}

    def games(self):
        try:
            return self.settings()["games"]
        except Exception:
            return []

    def save(self, games, keep):
        C.atomic_write_json(self._path(), {"games": games, "keep": keep})

    def run(self, reason="manual"):
        if not self.lock.acquire(blocking=False):
            return False                      # already running
        try:
            self.status.update(running=True, results=[], last_result="starting…")
            s = self.settings()
            c = C.tgt_cfg("ps4")
            deadline = time.time() + (self.FTP_WAIT if reason != "manual" else 0)
            while not C.probe_ftp(c["ip"], int(c["ftp_port"])):
                if time.time() >= deadline:
                    raise RuntimeError("FTP isn't answering (is GoldHEN's FTP on?)")
                time.sleep(5)
            if not SAVE_LOCK.acquire(timeout=600):      # wait for a running restore/backup
                raise RuntimeError("a save restore was still running")
            try:
                _c, ftp = open_ftp("ps4")
            except Exception:
                SAVE_LOCK.release()
                raise
            done = failed = 0
            try:
                users = _usernames(ftp)
                for gid in s["games"]:
                    for uid, name in users.items():
                        if ftp_ls_safe(ftp, f"/user/home/{uid}/savedata/{gid}") is None:
                            continue                  # this user has no saves for it
                        try:
                            note = ("automatic, PS4 turned on" if reason == "console started"
                                    else "automatic backup set, run by hand")
                            path, files = do_backup(ftp, gid, uid, user=name, tag="sched",
                                                    note=note, auto=True)
                            removed = self._trim(gid, uid, s["keep"])
                            done += 1
                            self.status["results"].append({"id": gid, "user": name, "ok": True,
                                                           "files": len(files), "trimmed": removed})
                        except ValueError:
                            continue                  # empty save folder
                        except ftplib.all_errors as e:
                            failed += 1
                            self.status["results"].append({"id": gid, "user": name, "ok": False, "error": str(e)})
            finally:
                ftp_quit(ftp)
                SAVE_LOCK.release()
            msg = f"{done} backup{'s' if done != 1 else ''} made" + (f", {failed} failed" if failed else "")
            log_event("save", f"automatic save backup ({reason}): {msg}", ok=not failed)
            notify_user("Save backup " + ("finished" if not failed else "had problems"), msg)
            self.status["last_result"] = msg
        except Exception as e:
            self.status["last_result"] = f"failed: {e}"
            log_event("save", f"automatic save backup ({reason}) failed: {e}", ok=False)
            notify_user("Save backup failed", str(e)[:200])
        finally:
            self.status.update(running=False, last_run=datetime.now().isoformat(timespec="seconds"))
            self.lock.release()
        return True

    @staticmethod
    def _trim(gid, uid, keep):
        olds = sorted(_backup_dir(gid, uid).glob(f"{gid}_*_sched.zip"))
        removed = 0
        for p in olds[:-keep]:
            try:
                p.unlink()
                removed += 1
            except OSError:
                pass
        return removed


AUTOBACKUP = AutoBackup()


@bp.get("/api/autobackup")
def api_autobackup():
    return jsonify({"ok": True, **AUTOBACKUP.settings(), "status": AUTOBACKUP.status,
                    "watching": WATCH.active(), "console_up": WATCH.up})


@bp.post("/api/autobackup")
def api_autobackup_set():
    data = request.get_json(force=True, silent=True) or {}
    cur = AUTOBACKUP.settings()
    games = data.get("games", cur["games"])
    if not isinstance(games, list) or not all(isinstance(g, str) and SAFE_ID.match(g) for g in games):
        return err("games must be a list of title IDs")
    try:
        keep = int(data.get("keep", cur["keep"]))
    except (TypeError, ValueError):
        return err("keep must be a number")
    if not 1 <= keep <= 50:
        return err("keep 1 to 50 backups")
    AUTOBACKUP.save(sorted(set(games)), keep)
    WATCH.start()
    return jsonify({"ok": True, **AUTOBACKUP.settings()})


@bp.post("/api/autobackup/run")
def api_autobackup_run():
    if AUTOBACKUP.status["running"]:
        return err("a backup run is already going", 409)
    if not AUTOBACKUP.games():
        return err("pick at least one game first")
    threading.Thread(target=AUTOBACKUP.run, args=("manual",), daemon=True).start()
    return jsonify({"ok": True})


WATCH = Watcher()


@bp.post("/api/payloads/watch")
def api_payloads_watch():
    data = request.get_json(force=True, silent=True) or {}
    with C.CONFIG_LOCK:          # read-modify-write as one step, like Settings save
        cfg = C.load_config()
        cfg["ps4"]["auto_send"] = bool(data.get("enabled"))
        C.save_config(cfg)
    if not WATCH.active():
        WATCH.up = None
        WATCH.last = ""
    return jsonify({"ok": True, "watch": WATCH.state()})


# =============================================================================
# saved consoles (more than one PS4 / PS5)
# =============================================================================
# The PS4 and PS5 slots in config.json are "the console in use". A saved
# console is a named copy of a slot; switching copies it back into the slot.
_prof_lock = threading.Lock()


def _profiles():
    d = C.read_json(DATA / "profiles.json", [], expect=list)
    return [p for p in d if isinstance(p, dict) and p.get("target") in ("ps4", "ps5") and isinstance(p.get("settings"), dict)]


def _same(a, b):
    keys = ("ip", "ftp_port", "payload_port", "ps4debug_port", "debug_port")
    return all(a.get(k) == b.get(k) for k in keys)


@bp.get("/api/profiles")
def api_profiles():
    cfg = C.load_config()
    out = []
    for p in _profiles():
        out.append({"id": p["id"], "name": p["name"], "target": p["target"], "ip": p["settings"].get("ip", ""),
                    "active": _same(p["settings"], cfg[p["target"]])})
    return jsonify({"ok": True, "profiles": out})


@bp.post("/api/profiles/save")
def api_profiles_save():
    """Save the console currently in use (PS4 or PS5 slot) under a name."""
    data = request.get_json(force=True, silent=True) or {}
    target = data.get("target")
    name = str(data.get("name", "")).strip()[:40]
    if target not in ("ps4", "ps5") or not name:
        return err("give the console a name")
    settings = dict(C.load_config()[target])
    with _prof_lock:
        profs = _profiles()
        same = next((p for p in profs if p["name"].lower() == name.lower() and p["target"] == target), None)
        if same:
            same["settings"] = settings                   # update a console saved under this name
        else:
            profs.append({"id": uuid.uuid4().hex[:8], "name": name, "target": target, "settings": settings})
        C.atomic_write_json(DATA / "profiles.json", profs)
    return api_profiles()


def _forget_old_console(old_ip, new_ip):
    """Another PS4: frozen values and memory searches belong to the old one.
    Never let the freezer write them into processes on the new console."""
    FREEZER._stop_all("stopped: you switched to another console")
    with _scan_lock:
        SCANS.clear()
    try:
        import pointers
        with pointers._lock:
            pointers.SESSIONS.clear()
    except Exception:
        pass


@bp.post("/api/profiles/use")
def api_profiles_use():
    pid = (request.get_json(force=True, silent=True) or {}).get("id")
    p = next((x for x in _profiles() if x["id"] == pid), None)
    if not p:
        return err("not found", 404)
    try:
        ipaddress.ip_address(str(p["settings"].get("ip", "")))
    except ValueError:
        return err("this saved console has no valid IP")
    with C.CONFIG_LOCK:
        cfg = C.load_config()
        slot = cfg[p["target"]]
        old_ip = slot.get("ip")
        for k, v in p["settings"].items():
            if k in slot:                                   # only known settings, same types as before
                slot[k] = v
        C.save_config(cfg)
    if p["target"] == "ps4":
        C.console_changed(old_ip, slot.get("ip"))
    log_event("console", f"switched {p['target'].upper()} to {p['name']} ({slot.get('ip')})")
    return jsonify({"ok": True, "config": cfg, "name": p["name"]})


@bp.post("/api/profiles/delete")
def api_profiles_delete():
    pid = (request.get_json(force=True, silent=True) or {}).get("id")
    with _prof_lock:
        C.atomic_write_json(DATA / "profiles.json", [p for p in _profiles() if p["id"] != pid])
    return api_profiles()


# =============================================================================
# captures (screenshots and videos)
# =============================================================================
# The console stores captures as
#   /user/av_contents/{photo,video}/<app>/<TITLE ID>/<folder>/<YYYYMMDD_HHMMSS_xxxxxxxx>.<ext>
# and a small thumbnail of each one at the same place under
#   /user/av_contents/thumbnails/{photo,video}/...  (name + ".jpg")
AV_ROOT = "/user/av_contents"
MEDIA_EXT = {"photo": (".jpg", ".png"), "video": (".mp4", ".webm", ".mkv")}
MEDIA_MAX = 3000
_thumb_lock = threading.Semaphore(1)       # GoldHEN FTP: few connection slots


def _media_time(name):
    m = re.match(r"(\d{4})(\d{2})(\d{2})_(\d{2})(\d{2})(\d{2})", name)
    return (f"{m[1]}-{m[2]}-{m[3]} {m[4]}:{m[5]}:{m[6]}") if m else ""


def _safe_av_path(path):
    """Only paths inside the capture folder, without '..' tricks."""
    path = str(path or "")
    parts = path.split("/")
    if not path.startswith(AV_ROOT + "/") or ".." in parts or "" in parts[1:] or "\\" in path:
        raise ValueError("not a capture path")
    return path


@bp.get("/api/media")
def api_media():
    target = request.args.get("target", "ps4")
    try:
        _c, ftp = open_ftp(target)
    except Exception as e:
        return err(e, 502)
    items, truncated = [], False
    try:
        for kind, exts in MEDIA_EXT.items():
            stack = [(f"{AV_ROOT}/{kind}", 0)]
            while stack and not truncated:
                path, depth = stack.pop()
                ents = ftp_ls_safe(ftp, path)
                for e in ents or []:
                    full = f"{path}/{e['name']}"
                    if e["type"] == "dir" and depth < 4:
                        stack.append((full, depth + 1))
                    elif e["type"] == "file" and e["name"].lower().endswith(exts):
                        rel = full[len(f"{AV_ROOT}/{kind}/"):].split("/")
                        items.append({"kind": kind, "path": full, "name": e["name"], "size": e["size"],
                                      "title_id": rel[1] if len(rel) > 2 else "",
                                      "time": _media_time(e["name"]),
                                      "thumb": f"{AV_ROOT}/thumbnails/{kind}/" + "/".join(rel) + ".jpg"})
                        if len(items) >= MEDIA_MAX:
                            truncated = True
                            break
        items.sort(key=lambda i: i["time"] or i["name"], reverse=True)
        return jsonify({"ok": True, "items": items, "truncated": truncated})
    except ftplib.all_errors as e:
        return err(f"FTP error: {e}", 502)
    finally:
        ftp_quit(ftp)


@bp.get("/api/media/thumb")
def api_media_thumb():
    """The console's own small thumbnail of a capture, cached on this PC."""
    try:
        path = _safe_av_path(request.args.get("path"))
    except ValueError as e:
        return err(e)
    if not path.startswith(AV_ROOT + "/thumbnails/"):
        return err("not a thumbnail path")
    cache = DATA / "cache" / "thumbs"
    cache.mkdir(parents=True, exist_ok=True)
    p = cache / (uuid.uuid5(uuid.NAMESPACE_URL, path).hex + ".jpg")
    none = p.with_suffix(".none")               # remembered "the console has no thumbnail"
    if none.exists():
        if time.time() - none.stat().st_mtime < 600:
            return err("no thumbnail", 404)
        none.unlink(missing_ok=True)
    if not p.exists():
        with _thumb_lock:
            if not p.exists():
                try:
                    _c, ftp = open_ftp(request.args.get("target", "ps4"))
                except Exception as e:
                    return err(e, 502)
                try:
                    blob = ftp_read_all(ftp, path)
                    tmp = p.with_suffix(".tmp")
                    tmp.write_bytes(blob)
                    tmp.replace(p)
                except ftplib.error_perm:
                    none.touch()                # don't ask the console again for 10 minutes
                    return err("no thumbnail", 404)
                except ftplib.all_errors as e:
                    return err(f"thumbnail not loaded: {e}", 502)
                finally:
                    ftp_quit(ftp)
    return send_file(p, mimetype="image/jpeg", max_age=7 * 86400)


# =============================================================================
# storage overview
# =============================================================================
@bp.get("/api/storage")
def api_storage():
    target = request.args.get("target", "ps4")
    try:
        _c, ftp = open_ftp(target)
    except Exception as e:
        return err(e, 502)

    def gen():
        deadline = time.time() + 150
        try:
            # 1) installed apps: sizes straight from LIST, fast
            yield jl({"step": "installed apps"})
            apps = []
            for e in ftp_ls_safe(ftp, "/user/app") or []:
                if e["type"] != "dir":
                    continue
                files = {x["name"]: x for x in ftp_ls_safe(ftp, f"/user/app/{e['name']}") or []}
                size = sum(x["size"] for x in files.values() if x["type"] == "file")
                patch = sum(x["size"] for x in ftp_ls_safe(ftp, f"/user/patch/{e['name']}") or []
                            if x["type"] == "file")
                apps.append({"id": e["name"], "app": size, "patch": patch})
            yield jl({"section": {"key": "apps", "label": "Installed apps & updates",
                                  "bytes": sum(a["app"] + a["patch"] for a in apps),
                                  "items": sorted(({"name": a["id"], "bytes": a["app"] + a["patch"],
                                                    "detail": {"app": a["app"], "patch": a["patch"]}}
                                                   for a in apps), key=lambda x: -x["bytes"])}})
            # 2) saves per user
            yield jl({"step": "saves"})
            saves = []
            for uid, name in _usernames(ftp).items():
                w = ftp_walk_size(ftp, f"/user/home/{uid}/savedata", deadline)
                saves.append({"name": name, "bytes": w["bytes"], "files": w["files"]})
            yield jl({"section": {"key": "saves", "label": "Game saves",
                                  "bytes": sum(s["bytes"] for s in saves), "items": saves}})
            # 3) /data folders (homebrew data, pkg drop folder, plugins, ...)
            yield jl({"step": "/data"})
            items = []
            for e in ftp_ls_safe(ftp, "/data") or []:
                if time.time() > deadline:
                    break
                if e["type"] == "dir":
                    yield jl({"step": f"/data/{e['name']}"})
                    w = ftp_walk_size(ftp, f"/data/{e['name']}", min(deadline, time.time() + 30))
                    items.append({"name": f"/data/{e['name']}", "bytes": w["bytes"], "files": w["files"],
                                  "partial": not w["complete"]})
                elif e["type"] == "file":
                    items.append({"name": f"/data/{e['name']}", "bytes": e["size"], "files": 1})
            items.sort(key=lambda x: -x["bytes"])
            yield jl({"section": {"key": "data", "label": "/data (homebrew data, pkg drop folder)",
                                  "bytes": sum(i["bytes"] for i in items), "items": items}})
            # 4) USB drives
            yield jl({"step": "USB drives"})
            usb = []
            for e in ftp_ls_safe(ftp, "/mnt") or []:
                if not e["name"].startswith("usb"):
                    continue
                ents = ftp_ls_safe(ftp, f"/mnt/{e['name']}")
                if not ents:
                    continue
                w = ftp_walk_size(ftp, f"/mnt/{e['name']}", min(deadline, time.time() + 40))
                usb.append({"name": f"/mnt/{e['name']}", "bytes": w["bytes"], "files": w["files"],
                            "partial": not w["complete"]})
            yield jl({"section": {"key": "usb", "label": "USB drives (used space)",
                                  "bytes": sum(u["bytes"] for u in usb), "items": usb}})
            yield jl({"done": {"ok": True}})
        except GeneratorExit:
            raise
        except Exception as e:
            yield jl({"done": {"ok": False, "error": str(e)}})
        finally:
            ftp_quit(ftp)

    return ndjson(gen())


# =============================================================================
# memory search (read-only)
# =============================================================================
TYPES = {
    "u8": ("<u1", 1), "u16": ("<u2", 2), "u32": ("<u4", 4), "u64": ("<u8", 8),
    "i8": ("<i1", 1), "i16": ("<i2", 2), "i32": ("<i4", 4), "i64": ("<i8", 8),
    "f32": ("<f4", 4), "f64": ("<f8", 8),
}
SCAN_CHUNK = 1 << 20           # 1 MB reads are fastest over PS4Debug (~7 MB/s)
SCAN_MAX_HITS = 2_000_000
SCANS = {}                     # id -> session
_scan_lock = threading.Lock()


def parse_scan_value(vtype, raw):
    raw = str(raw).strip()
    if vtype == "string":
        if not raw:
            raise ValueError("enter some text")
        return raw.encode("utf-8")
    if vtype == "hex":
        h = re.sub(r"[\s,]|0x", "", raw, flags=re.I)
        if not h or len(h) % 2 or not re.fullmatch(r"[0-9a-fA-F]+", h):
            raise ValueError("hex bytes like 'DE AD BE EF'")
        return bytes.fromhex(h)
    dt, size = TYPES[vtype]
    if vtype.startswith("f"):
        return float(raw)
    v = int(raw, 0)
    lo, hi = (0, 2 ** (8 * size) - 1) if vtype.startswith("u") else (-(2 ** (8 * size - 1)), 2 ** (8 * size - 1) - 1)
    if not lo <= v <= hi:
        raise ValueError(f"value out of range for {vtype} ({lo}..{hi})")
    return v


def float_match(arr, target):
    tol = max(abs(target) * 1e-5, 1e-4)
    return np.abs(arr - target) <= tol


def scan_regions(maps, which):
    out = []
    for m in maps:
        if not m.prot & 1:
            continue
        size = m.end - m.start
        if size <= 0 or size > 0x40000000:      # skip the giant reserved entry
            continue
        if which == "rw" and not m.prot & 2:
            continue
        out.append(m)
    out.sort(key=lambda m: m.start)
    # drop regions fully covered by an earlier one
    merged = []
    for m in out:
        if merged and m.start < merged[-1].end:
            continue
        merged.append(m)
    return merged


def _new_session(pid, vtype, size, addrs, vals, regions_desc):
    sid = uuid.uuid4().hex[:8]
    with _scan_lock:
        SCANS[sid] = {"pid": pid, "type": vtype, "size": size, "addrs": addrs, "vals": vals,
                      "round": 1, "created": time.time(), "regions": regions_desc}
        for old in sorted(SCANS, key=lambda k: SCANS[k]["created"])[:-4]:
            SCANS.pop(old, None)       # keep the last 4 sessions in memory
    return sid


def _values_as_text(vtype, vals, size):
    if vtype in ("string", "hex"):
        return [bytes(v).hex(" ").upper() if vtype == "hex" else bytes(v).decode("utf-8", "replace")
                for v in vals]
    if vtype.startswith("f"):
        return [float(f"{float(v):.6g}") for v in vals]
    return [int(v) for v in vals]


def _results_payload(sid, offset=0, limit=200):
    s = SCANS[sid]
    a = s["addrs"][offset:offset + limit]
    v = s["vals"][offset:offset + limit]
    return {"id": sid, "pid": s["pid"], "type": s["type"], "count": int(len(s["addrs"])),
            "round": s["round"], "offset": offset,
            "results": [{"addr": f"0x{int(x):X}", "value": y}
                        for x, y in zip(a, _values_as_text(s["type"], v, s["size"]))]}


@bp.post("/api/ps4/scan/start")
def api_scan_start():
    """First scan: find every address in the process holding `value`. Streams progress."""
    if np is None:
        return err("numpy is not installed (pip install numpy)")
    data = request.get_json(force=True, silent=True) or {}
    try:
        pid = int(str(data.get("pid", "")).strip())
        vtype = str(data.get("type", "i32"))
        if vtype not in TYPES and vtype not in ("string", "hex"):
            return err("unknown value type")
        value = parse_scan_value(vtype, data.get("value", ""))
    except ValueError as e:
        return err(str(e) if str(e) else "bad value")
    which = "all" if data.get("regions") == "all" else "rw"
    aligned = data.get("aligned", True) is not False
    c = C.tgt_cfg("ps4")
    if C.ps4debug is None:
        return err("ps4debug library not installed")

    def gen():
        ps4 = C.ps4debug.PS4Debug(c["ip"], int(c.get("ps4debug_port") or 744))
        t0 = time.time()
        hits_a, hits_v = [], []
        nhits = 0
        try:
            maps = C.run_async(ps4.get_process_maps(pid), 10) or []
            regions = scan_regions(maps, which)
            if not regions:
                yield jl({"done": {"ok": False, "error": "no readable memory regions for that PID"}})
                return
            total = sum(m.end - m.start for m in regions)
            done_bytes = 0
            last = 0
            if vtype in TYPES:
                dt, size = TYPES[vtype]
                is_float = vtype.startswith("f")
            else:
                size = len(value)

            # each chunk takes the shared connection briefly, so other requests
            # (and frozen values) keep working while a long scan runs
            if True:
                for m in regions:
                    a = m.start
                    while a < m.end:
                        n = min(SCAN_CHUNK, m.end - a)
                        # strings/bytes can straddle chunks: overlap by size-1
                        extra = 0 if vtype in TYPES else min(size - 1, m.end - a - n)
                        blob = C.run_async(ps4.read_memory(pid, a, n + extra), 20)
                        if blob is not None:
                            b = bytes(blob)
                            if vtype in TYPES:
                                steps = [0] if aligned else range(size)
                                for off in steps:
                                    usable = (len(b) - off) // size * size
                                    if usable <= 0:
                                        continue
                                    arr = np.frombuffer(b, dtype=dt, count=usable // size, offset=off)
                                    idx = np.nonzero(float_match(arr, value) if is_float else arr == value)[0]
                                    if len(idx):
                                        hits_a.append(np.uint64(a + off) + idx.astype(np.uint64) * np.uint64(size))
                                        hits_v.append(arr[idx].copy())
                                        nhits += len(idx)
                            else:
                                i = b.find(value)
                                found = []
                                while i != -1 and i < n:
                                    found.append(a + i)
                                    i = b.find(value, i + 1)
                                if found:
                                    hits_a.append(np.array(found, dtype=np.uint64))
                                    hits_v.extend([value] * len(found))
                                    nhits += len(found)
                        a += n
                        done_bytes += n
                        if nhits > SCAN_MAX_HITS:
                            break
                        now = time.time()
                        if now - last > 0.4:
                            last = now
                            yield jl({"progress": {"done": done_bytes, "total": total, "hits": nhits,
                                                   "region": C.map_name(m), "secs": round(now - t0, 1)}})
                    if nhits > SCAN_MAX_HITS:
                        break
            addrs = np.concatenate(hits_a) if hits_a else np.array([], dtype=np.uint64)
            if vtype in TYPES:
                vals = np.concatenate(hits_v) if hits_v else np.array([], dtype=TYPES[vtype][0])
            else:
                vals = hits_v
            # next-scan uses searchsorted on the addresses, so they must be in
            # order (unaligned scans and the region list don't guarantee it)
            order = np.argsort(addrs, kind="stable")
            addrs = addrs[order]
            vals = vals[order] if vtype in TYPES else [vals[i] for i in order]
            sid = _new_session(pid, vtype, size, addrs, vals,
                               f"{len(regions)} {'writable' if which == 'rw' else 'readable'} regions, "
                               f"{total / 1048576:.0f} MB")
            out = _results_payload(sid)
            out.update(ok=True, secs=round(time.time() - t0, 1), scanned=done_bytes,
                       truncated=nhits > SCAN_MAX_HITS)
            yield jl({"done": out})
        except GeneratorExit:
            raise
        except Exception as e:
            yield jl({"done": {"ok": False, "error": _dbg_msg(e)}})

    return ndjson(gen())


def _dbg_msg(e):
    resp = C.ps4dbg_err(e)
    try:
        return resp[0].get_json()["error"]
    except Exception:
        return str(e)


@bp.post("/api/ps4/scan/next")
def api_scan_next():
    """Narrow down: keep only candidates whose current value matches the rule."""
    data = request.get_json(force=True, silent=True) or {}
    sid = data.get("id")
    s = SCANS.get(sid)
    if not s:
        return err("scan expired. Start a new scan", 404)
    mode = data.get("mode", "exact")
    if mode not in ("exact", "changed", "unchanged", "increased", "decreased"):
        return err("unknown compare mode")
    vtype, size = s["type"], s["size"]
    if vtype in ("string", "hex") and mode in ("increased", "decreased"):
        return err("increased/decreased only work for numbers")
    try:
        value = parse_scan_value(vtype, data.get("value", "")) if mode == "exact" else None
    except ValueError as e:
        return err(str(e) or "bad value")
    c = C.tgt_cfg("ps4")

    def gen():
        ps4 = C.ps4debug.PS4Debug(c["ip"], int(c.get("ps4debug_port") or 744))
        t0 = last = time.time()
        addrs = s["addrs"]
        old = s["vals"]
        total = len(addrs)
        keep_a, keep_v = [], []
        try:
            if True:
                i = 0
                while i < total:
                    start = int(addrs[i])
                    # every candidate that fits in one 1 MB window is read together
                    j = int(np.searchsorted(addrs, np.uint64(start + SCAN_CHUNK - size), side="right"))
                    j = max(j, i + 1)
                    end = int(addrs[j - 1]) + size
                    blob = C.run_async(ps4.read_memory(s["pid"], start, end - start), 20)
                    if blob is not None:
                        b = np.frombuffer(bytes(blob), dtype=np.uint8)
                        offs = (addrs[i:j] - np.uint64(start)).astype(np.int64)
                        gather = b[offs[:, None] + np.arange(size)]
                        if vtype in TYPES:
                            cur = gather.copy().view(TYPES[vtype][0]).reshape(-1)
                            prev = old[i:j]
                            if mode == "exact":
                                ok = float_match(cur, value) if vtype.startswith("f") else cur == value
                            elif mode == "changed":
                                ok = cur != prev
                            elif mode == "unchanged":
                                ok = cur == prev
                            elif mode == "increased":
                                ok = cur > prev
                            else:
                                ok = cur < prev
                            keep_a.append(addrs[i:j][ok])
                            keep_v.append(cur[ok])
                        else:
                            curs = [bytes(row) for row in gather]
                            prev = old[i:j]
                            for k, cb in enumerate(curs):
                                hit = (cb == value) if mode == "exact" else \
                                      (cb != prev[k]) if mode == "changed" else (cb == prev[k])
                                if hit:
                                    keep_a.append(np.array([addrs[i + k]], dtype=np.uint64))
                                    keep_v.append(cb)
                    i = j
                    now = time.time()
                    if now - last > 0.4:
                        last = now
                        yield jl({"progress": {"done": i, "total": total, "secs": round(now - t0, 1)}})
            new_a = np.concatenate(keep_a) if keep_a else np.array([], dtype=np.uint64)
            if vtype in TYPES:
                new_v = np.concatenate(keep_v) if keep_v else np.array([], dtype=TYPES[vtype][0])
            else:
                new_v = keep_v
            with _scan_lock:
                s["addrs"], s["vals"] = new_a, new_v
                s["round"] += 1
            out = _results_payload(sid)
            out.update(ok=True, secs=round(time.time() - t0, 1), before=total)
            yield jl({"done": out})
        except GeneratorExit:
            raise
        except Exception as e:
            yield jl({"done": {"ok": False, "error": _dbg_msg(e)}})

    with _scan_lock:                 # one next-scan per session at a time
        if s.get("busy"):
            return err("this scan is already being narrowed, wait for it to finish", 409)
        s["busy"] = True
    resp = ndjson(gen())

    def _release():
        s["busy"] = False
    resp.call_on_close(_release)
    return resp


@bp.get("/api/ps4/scan/results")
def api_scan_results():
    sid = request.args.get("id")
    if sid not in SCANS:
        return err("scan expired. Start a new scan", 404)
    try:
        off = max(0, int(request.args.get("offset", 0)))
    except ValueError:
        off = 0
    return jsonify({"ok": True, **_results_payload(sid, off)})


@bp.post("/api/ps4/scan/refresh")
def api_scan_refresh():
    """Re-read the current values of up to 200 shown results (no narrowing)."""
    data = request.get_json(force=True, silent=True) or {}
    s = SCANS.get(data.get("id"))
    if not s:
        return err("scan expired. Start a new scan", 404)
    off = max(0, int(data.get("offset", 0) or 0))
    addrs = [int(a) for a in s["addrs"][off:off + 200]]
    c = C.tgt_cfg("ps4")
    vtype, size = s["type"], s["size"]

    async def go():
        ps4 = C.ps4debug.PS4Debug(c["ip"], int(c.get("ps4debug_port") or 744))
        out = []
        async with ps4.pool.get_socket() as (r, w):
            for a in addrs:
                b = await ps4.read_memory(s["pid"], a, size, reader=r, writer=w)
                out.append(bytes(b) if b is not None else None)
        return out

    try:
        raw = C.run_async(go(), 30)
    except Exception as e:
        return C.ps4dbg_err(e)
    vals = []
    for b in raw:
        if b is None:
            vals.append(None)
        elif vtype in TYPES:
            vals.append(_values_as_text(vtype, np.frombuffer(b, dtype=TYPES[vtype][0]), size)[0])
        else:
            vals.append(_values_as_text(vtype, [b], size)[0])
    return jsonify({"ok": True, "values": [{"addr": f"0x{a:X}", "value": v} for a, v in zip(addrs, vals)]})


# =============================================================================
# memory editor: write values / bytes, undo, cheat list with freeze
# =============================================================================
WRITES = []                    # undo history, newest last (in memory)
_write_lock = threading.Lock()
_pinfo_cache = {}


def encode_value(vtype, raw):
    """Value text -> bytes for the given type (little-endian)."""
    v = parse_scan_value(vtype, raw)
    if vtype in ("string", "hex"):
        return v
    return np.array([v], dtype=TYPES[vtype][0]).tobytes()


def decode_value(vtype, b):
    if b is None:
        return None
    if vtype == "hex":
        return bytes(b).hex(" ").upper()
    if vtype == "string":
        return bytes(b).split(b"\0", 1)[0].decode("utf-8", "replace")
    return _values_as_text(vtype, np.frombuffer(bytes(b), dtype=TYPES[vtype][0]), 0)[0]


async def _proc_info(ps4, pid):
    hit = _pinfo_cache.get(pid)
    if hit and time.time() - hit[0] < 30:
        return hit[1]
    full = True
    try:
        pi = await ps4.get_process_info(pid)
        info = {"name": str(pi.name).split("\0", 1)[0], "title_id": str(pi.title_id).split("\0", 1)[0]}
    except (OSError, TimeoutError, asyncio.TimeoutError, ConnectionError):
        raise          # connection trouble: report it, don't treat the PID as "unknown"
    except Exception as e:
        if "Unable to receive" in str(e):
            raise      # ps4debug's own "socket closed mid-read" error
        info = {"name": "", "title_id": ""}
    if not info["name"]:
        # some system processes return an empty info block; use the process list
        full = False
        for p in await ps4.get_processes():      # connection errors propagate here too
            if p.pid == pid:
                info["name"] = str(p.name).split("\0", 1)[0]
                break
    if info["name"] and full:
        _pinfo_cache[pid] = (time.time(), info)  # cache only complete answers
    return info


def is_game_process(info):
    return info.get("name", "").lower() == "eboot.bin"


async def _checked_write(ps4, pid, addr, data, allow_code=False, allow_system=False, expect=None,
                         check_only=False):
    """Validate the target, write, read back. Returns a result dict.
    check_only: run every check but don't write (to validate a group of
    patches before writing any of them).
    expect = {"name", "title_id"}: refuse unless the PID still belongs to that
    process (PIDs are reused after a game closes or the console reboots)."""
    if expect is not None:
        _pinfo_cache.pop(pid, None)          # must be current, not up to 30 s old
    info = await _proc_info(ps4, pid)
    mismatch = False
    if expect is not None:
        want_tid = expect.get("title_id") or ""
        have_tid = info.get("title_id") or ""
        mismatch = (not info.get("name") or info.get("name") != expect.get("name")
                    # title IDs only count when both lookups returned one
                    or bool(want_tid and have_tid and want_tid != have_tid))
    if mismatch:
        now = info.get("name") or "no process"
        return {"ok": False, "error": f"PID {pid} is now '{now}'"
                f"{' (' + info['title_id'] + ')' if info.get('title_id') else ''}, not the "
                f"'{expect.get('name')}'{' (' + expect['title_id'] + ')' if expect.get('title_id') else ''} "
                "that was edited. The game was closed or the console restarted, so undo is no longer safe."}
    if not is_game_process(info) and not allow_system:
        return {"ok": False, "need_confirm": "system",
                "error": f"PID {pid} is '{info.get('name') or 'unknown'}', a system process, not a game. "
                         "Editing it can crash or freeze the console."}
    maps = list(await ps4.get_process_maps(pid) or [])
    region = C.find_region(maps, addr)
    end_region = C.find_region(maps, addr + len(data) - 1)
    if region is None or end_region is None:
        return {"ok": False, "error": f"0x{addr:X} is not mapped in PID {pid}"}
    for r in (region, end_region):
        if r.prot & 4:          # executable = code, even when mapped rwx on a jailbroken console
            if allow_code:
                continue
            return {"ok": False, "need_confirm": "code",
                    "error": f"0x{addr:X} is in '{C.map_name(r)}' ({C.prot_str(r.prot)}), which is code. "
                             "Patching code is how many cheats work, but a wrong patch crashes the game."}
        if not r.prot & 2:
            return {"ok": False, "error": f"0x{addr:X} is in '{C.map_name(r)}' ({C.prot_str(r.prot)}), which is read-only"}
    if check_only:
        return {"ok": True, "checked": True, "process": info}
    old = await ps4.read_memory(pid, addr, len(data))
    if old is None:
        return {"ok": False, "error": f"could not read 0x{addr:X} before writing"}
    status = await ps4.write_memory(pid, addr, bytes(data))
    new = await ps4.read_memory(pid, addr, len(data))
    ok = new is not None and bytes(new) == bytes(data)
    res = {"ok": ok, "old": bytes(old), "new": bytes(new or b""), "status": str(status),
           "process": info, "region": C.map_name(region)}
    if not ok:
        res["error"] = f"write did not stick (console said {status})"
    return res


def _run(coro, timeout=15):
    return C.run_async(coro, timeout)


def _parse_target(data):
    pid = int(str(data.get("pid", "")).strip())
    addr = int(str(data.get("addr", "")).strip(), 0)
    if not 0 < addr < 2 ** 64:
        raise ValueError("bad address")
    return pid, addr


@bp.post("/api/ps4/write")
def api_ps4_write():
    """Write a typed value or raw hex bytes to process memory (with undo)."""
    data = request.get_json(force=True, silent=True) or {}
    try:
        pid, addr = _parse_target(data)
        vtype = str(data.get("type", "hex"))
        if vtype not in TYPES and vtype not in ("string", "hex"):
            return err("unknown value type")
        blob = encode_value(vtype, data.get("value", ""))
        if not 0 < len(blob) <= 4096:
            return err("write 1 to 4096 bytes at a time")
    except ValueError as e:
        return err(str(e) or "bad input")
    if np is None or C.ps4debug is None:
        return err("numpy and ps4debug are required")
    c = C.tgt_cfg("ps4")
    try:
        res = _run(_checked_write(C.ps4debug.PS4Debug(c["ip"], int(c.get("ps4debug_port") or 744)), pid, addr, blob,
                                  bool(data.get("allow_code")), bool(data.get("allow_system"))))
    except Exception as e:
        return C.ps4dbg_err(e)
    if not res["ok"]:
        out = {"ok": False, "error": res["error"]}
        if res.get("need_confirm"):
            out["need_confirm"] = res["need_confirm"]
        return jsonify(out), (409 if res.get("need_confirm") else 400)
    entry = {"id": uuid.uuid4().hex[:8], "t": datetime.now().isoformat(timespec="seconds"),
             "pid": pid, "addr": f"0x{addr:X}", "type": vtype, "old": res["old"].hex(), "new": res["new"].hex(),
             "process": res["process"].get("name", ""), "title_id": res["process"].get("title_id", ""),
             "undone": False, "host": c["ip"]}          # the console it was written on
    with _write_lock:
        WRITES.append(entry)
        del WRITES[:-100]
    log_event("memory", f"PID {pid} {entry['process']} {entry['addr']}: {decode_value(vtype, res['old'])} -> "
                        f"{decode_value(vtype, res['new'])} ({vtype})")
    return jsonify({"ok": True, **entry, "old_value": decode_value(vtype, res["old"]),
                    "new_value": decode_value(vtype, res["new"])})


@bp.get("/api/ps4/writes")
def api_ps4_writes():
    with _write_lock:
        items = [dict(w, old_value=decode_value(w["type"], bytes.fromhex(w["old"])),
                      new_value=decode_value(w["type"], bytes.fromhex(w["new"]))) for w in WRITES[::-1]]
    return jsonify({"ok": True, "items": items})


@bp.post("/api/ps4/undo")
def api_ps4_undo():
    data = request.get_json(force=True, silent=True) or {}
    with _write_lock:
        w = next((x for x in WRITES if x["id"] == data.get("id")), None)
    if not w:
        return err("not in history", 404)
    if w["undone"]:
        return err("already undone")
    c = C.tgt_cfg("ps4")
    if w.get("host") != c["ip"]:
        return err(f"this change was made on another console ({w.get('host')}); switch back to it to undo", 409)
    try:
        res = _run(_checked_write(C.ps4debug.PS4Debug(c["ip"], int(c.get("ps4debug_port") or 744)), w["pid"], int(w["addr"], 16),
                                  bytes.fromhex(w["old"]), allow_code=True, allow_system=True,
                                  expect={"name": w["process"], "title_id": w.get("title_id", "")}))
    except Exception as e:
        return C.ps4dbg_err(e)
    if not res["ok"]:
        return err(res["error"], 409 if "no longer safe" in res.get("error", "") else 502)
    w["undone"] = True
    log_event("memory", f"undo PID {w['pid']} {w['addr']} -> {decode_value(w['type'], bytes.fromhex(w['old']))}")
    return jsonify({"ok": True})


FREEZE_PROOF_SECS = 120


def _recently_written(pid, addr, blob):
    """True if `blob` was written to pid/addr through _checked_write in the
    last couple of minutes (and not undone)."""
    try:
        want_addr = int(str(addr), 16) if str(addr).lower().startswith("0x") else int(addr)
    except ValueError:
        return False
    cutoff = datetime.now().timestamp() - FREEZE_PROOF_SECS
    host = C.tgt_cfg("ps4")["ip"]                  # a write on another console proves nothing here
    with _write_lock:
        for w in reversed(WRITES):
            try:
                t = datetime.fromisoformat(w["t"]).timestamp()
            except ValueError:
                continue
            if t < cutoff:
                break
            if (w.get("host") == host and w["pid"] == int(pid) and int(w["addr"], 16) == want_addr and not w["undone"]
                    and w["new"] == bytes(blob).hex()):
                return True
    return False


# ---- cheat list (saved addresses) + freeze ---------------------------------
_cheat_lock = threading.Lock()


def _cheats_path():
    return DATA / "cheats.json"


def read_cheats():
    return C.read_json(_cheats_path(), [], expect=list)


def write_cheats(items):
    C.atomic_write_json(_cheats_path(), items)


def _cheat_size(it):
    return TYPES[it["type"]][1] if it["type"] in TYPES else max(1, int(it.get("size") or 16))


@bp.get("/api/cheats")
def api_cheats():
    items = read_cheats()
    if request.args.get("live") and items and C.ps4debug is not None:
        c = C.tgt_cfg("ps4")

        async def go():
            ps4 = C.ps4debug.PS4Debug(c["ip"], int(c.get("ps4debug_port") or 744))
            out = {}
            async with ps4.pool.get_socket() as (r, w):
                for it in items:
                    b = await ps4.read_memory(int(it["pid"]), int(it["addr"], 16), _cheat_size(it),
                                              reader=r, writer=w)
                    out[it["id"]] = decode_value(it["type"], b)
            return out

        try:
            live = _run(go(), 10)
            for it in items:
                it["current"] = live.get(it["id"])
        except Exception as e:
            return jsonify({"ok": True, "items": items, "live_error": str(e), "freeze": FREEZER.state()})
    return jsonify({"ok": True, "items": items, "freeze": FREEZER.state()})


@bp.post("/api/cheats/add")
def api_cheats_add():
    data = request.get_json(force=True, silent=True) or {}
    try:
        pid, addr = _parse_target(data)
    except ValueError as e:
        return err(str(e) or "bad pid/address")
    vtype = str(data.get("type", "i32"))
    if vtype not in TYPES and vtype not in ("string", "hex"):
        return err("unknown value type")
    try:
        size = max(0, min(int(data.get("size") or 0), 4096))
    except (TypeError, ValueError):
        return err("size must be a number")
    item = {"id": uuid.uuid4().hex[:8], "label": str(data.get("label") or f"0x{addr:X}")[:60],
            "pid": pid, "addr": f"0x{addr:X}", "type": vtype, "frozen": False, "value": "",
            "size": size, "added": datetime.now().isoformat(timespec="seconds")}
    if data.get("pointer"):
        import pointers
        try:
            ch = pointers.parse_chain(data["pointer"])
        except ValueError as e:
            return err(str(e))
        item["pointer"] = {"module": ch["module"], "offset": f"0x{ch['offset']:X}",
                           "offsets": [f"0x{o:X}" for o in ch["offsets"]]}
    with _cheat_lock:
        items = read_cheats()
        if any(i["pid"] == pid and i["addr"] == item["addr"] and i["type"] == vtype for i in items):
            return err("already in the list")
        items.append(item)
        write_cheats(items)
    return jsonify({"ok": True, "item": item})


@bp.post("/api/cheats/update")
def api_cheats_update():
    data = request.get_json(force=True, silent=True) or {}
    with _cheat_lock:
        items = read_cheats()
        it = next((i for i in items if i["id"] == data.get("id")), None)
        if not it:
            return err("not found", 404)
        if "label" in data:
            it["label"] = str(data["label"]).strip()[:60] or it["addr"]
        unfrozen = False
        if "pid" in data:
            try:
                new_pid = int(data["pid"])
            except (TypeError, ValueError):
                return err("PID must be a number")
            if new_pid != it["pid"] and it.get("frozen"):
                # the new PID never went through the checked write (game check,
                # code check, confirmation), so stop freezing; re-freezing does
                it["frozen"] = False
                unfrozen = True
            it["pid"] = new_pid
        if "frozen" in data:
            want = bool(data["frozen"])
            if want:
                val = str(data.get("value", it.get("value", ""))).strip()
                try:
                    blob = encode_value(it["type"], val)
                except ValueError as e:
                    return err(f"freeze value: {e}")
                # The freezer writes without asking, so only freeze a value that was
                # just written to this exact place through the checked write (game
                # check, code check, confirmation). The page always does that first.
                if not _recently_written(it["pid"], it["addr"], blob):
                    return err("write this value once first (Set), so the safety checks run, then freeze it", 409)
                it["value"] = val
            it["frozen"] = want
        write_cheats(items)
        FREEZER.reload(items)      # inside the lock: overlapping requests reload in save order
    out = {"ok": True, "item": it}
    if unfrozen:
        out["message"] = "PID changed, so the freeze was turned off. Tick Freeze again to check and write to the new PID."
    return jsonify(out)


@bp.post("/api/cheats/refind")
def api_cheats_refind():
    """Follow a saved pointer path in a (new) process and move the saved
    address there. A frozen entry is unfrozen: the new address hasn't been
    through the checked write yet."""
    import pointers
    data = request.get_json(force=True, silent=True) or {}
    try:
        pid = int(data.get("pid"))
    except (TypeError, ValueError):
        return err("PID must be a number")
    with _cheat_lock:
        it = next((i for i in read_cheats() if i["id"] == data.get("id")), None)
    if not it or not it.get("pointer"):
        return err("no pointer path saved for this address", 404)
    try:
        chain = pointers.parse_chain(it["pointer"])
        addr = C.run_async(pointers.resolve(pointers._new_ps4(), pid, chain), 15)
    except ValueError as e:
        return err(str(e))
    except Exception as e:
        return C.ps4dbg_err(e)
    if addr is None:
        return err(f"the path doesn't lead anywhere in PID {pid}: is the game running and in the same state?", 404)
    with _cheat_lock:
        items = read_cheats()
        it = next((i for i in items if i["id"] == data.get("id")), None)
        if not it:
            return err("not found", 404)
        moved = it["pid"] != pid or it["addr"] != f"0x{addr:X}"
        was_frozen = bool(it.get("frozen")) and moved
        it["pid"], it["addr"] = pid, f"0x{addr:X}"
        if was_frozen:
            it["frozen"] = False
        write_cheats(items)
        FREEZER.reload(items)
    msg = f"found at 0x{addr:X} in PID {pid}" + ("; the freeze was turned off, tick Freeze again" if was_frozen else "")
    return jsonify({"ok": True, "addr": f"0x{addr:X}", "pid": pid, "message": msg})


@bp.post("/api/cheats/delete")
def api_cheats_delete():
    data = request.get_json(force=True, silent=True) or {}
    with _cheat_lock:
        items = [i for i in read_cheats() if i["id"] != data.get("id")]
        write_cheats(items)
        FREEZER.reload(items)
    return jsonify({"ok": True})


class Freezer:
    """Keeps frozen cheat values written (every 250 ms) on one PS4Debug connection."""
    INTERVAL = 0.25

    def __init__(self):
        self.lock = threading.Lock()
        self.items = []
        self.errors = {}
        self.writes = 0
        self._wake = threading.Event()
        self._thread = None
        self.host, self.port = None, 744

    def state(self):
        with self.lock:
            return {"active": len(self.items), "writes": self.writes, "errors": dict(self.errors)}

    def reload(self, cheats=None):
        items, bad = [], {}
        if cheats is None:
            with _cheat_lock:
                cheats = read_cheats()
        for it in cheats:
            if it.get("frozen"):
                try:
                    items.append((it["id"], int(it["pid"]), int(it["addr"], 16), encode_value(it["type"], it["value"])))
                except Exception as e:
                    bad[it["id"]] = str(e)
        ps4 = C.tgt_cfg("ps4")
        with self.lock:
            # the console these values belong to; they're never written anywhere else
            self.host, self.port = ps4["ip"], int(ps4.get("ps4debug_port") or 744)
            self.items = items
            keep = {i[0] for i in items}
            self.errors = {k: v for k, v in self.errors.items() if k in keep}
            self.errors.update(bad)
        if items and self._thread is None:
            self._thread = threading.Thread(target=self.run, name="freezer", daemon=True)
            self._thread.start()
        self._wake.set()

    def run(self):
        while True:
            try:
                self._step()
            except Exception:
                time.sleep(1)            # never let this thread die: reload() won't start another

    def _step(self):
            with self.lock:
                items = list(self.items)
                host, port = self.host, self.port
            if not items:
                self._wake.wait(5)
                self._wake.clear()
                return
            try:
                same = self._same_console(host)
            except Exception:            # config.json briefly locked (antivirus, sync): skip a turn
                time.sleep(1)
                return
            if not same:
                return
            try:
                # one short turn on the shared connection per cycle, so other
                # requests get in between (PS4Debug serves one client at a time)
                C.run_async(self._cycle(items, host, port), 5)
                self.timeouts = 0
            except (TimeoutError, asyncio.TimeoutError) as e:
                # usually just a long read/scan holding the shared connection;
                # only a run of timeouts (~20 s) means the console is gone
                self.timeouts = getattr(self, "timeouts", 0) + 1
                if self.timeouts >= 3:
                    self.timeouts = 0
                    self._stop_all("stopped: PS4Debug stopped answering. Check the PID and freeze again.")
                else:
                    with self.lock:
                        for i in items:
                            self.errors[i[0]] = "waiting for PS4Debug (busy)…"
                time.sleep(1)
            except Exception as e:
                # PS4Debug went away (console rebooted, payload closed). PIDs are
                # reused after a reboot, so never resume writing to the old ones:
                # unfreeze everything and let the user freeze again.
                self.timeouts = 0
                self._stop_all(f"stopped: lost the PS4Debug connection ({e or type(e).__name__}). "
                               f"Check the PID and freeze again.")
                time.sleep(2)
            time.sleep(self.INTERVAL)

    def _same_console(self, host):
        """False (and everything unfrozen) once the PS4 setting points at
        another console, however it was changed."""
        if host == C.tgt_cfg("ps4")["ip"]:
            return True
        self._stop_all("stopped: you switched to another console")
        return False

    def _stop_all(self, why):
        # Same lock order as cheats update/delete (_cheat_lock, then self.lock),
        # so a Freeze clicked at this moment either happens fully before (and is
        # stopped here) or fully after (and stays frozen in both file and memory).
        with _cheat_lock:
            with self.lock:              # stop writing first: this part can't fail
                ids = [i[0] for i in self.items]
                self.items = []
                for cid in ids:
                    self.errors[cid] = why
            # record it in cheats.json, best effort: a locked file must not
            # kill this thread, or freezing would never start again
            try:
                cheats = read_cheats()
                for c in cheats:
                    if c.get("id") in ids:
                        c["frozen"] = False
                write_cheats(cheats)
            except Exception as e:
                with self.lock:
                    for cid in ids:
                        self.errors[cid] = why + f" (couldn't update the saved list: {e})"
        if ids:
            try:
                log_event("cheat", f"stopped {len(ids)} frozen value(s): lost the PS4Debug connection", ok=False)
            except Exception:
                pass

    async def _cycle(self, items, host, port):
        ps4 = C.ps4debug.PS4Debug(host, port)
        async with ps4.pool.get_socket() as (r, w):
            for cid, pid, addr, blob in items:
                st = await ps4.write_memory(pid, addr, blob, reader=r, writer=w)
                with self.lock:
                    if "SUCCESS" in str(st):
                        self.writes += 1
                        self.errors.pop(cid, None)
                    else:
                        self.errors[cid] = f"write failed ({st}); has the game closed?"


FREEZER = Freezer()
