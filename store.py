"""Homebrew store: browse a homebrew catalog and install from it.

A store source serves one of two catalogs:
- the PKG-Zone website's JSON catalog ({source}/api/v1/catalog; the default,
  https://pkg-zone.com), or
- a store.db (SQLite, table "homebrews") like the PS4 Homebrew Store app reads.
It's only downloaded when you press "Load catalog", then cached in data/cache.
With Remote Package Installer running, "Install on PS4" asks the console to
download the package straight from the store; otherwise use the download
link and the Packages page.
"""
import http.client
import ipaddress
import json
import re
import socket
import sqlite3
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from flask import Blueprint, jsonify, request

import features as F
import remoteinstall as R

bp = Blueprint("store", __name__)
C = F.C

DEFAULT_SOURCE = "https://pkg-zone.com"
MAX_DB = 64 * 1024 * 1024
MAX_ITEMS = 5000
_lock = threading.Lock()
WANT = {"id": "id", "name": "name", "author": "Author", "desc": "desc", "image": "image",
        "package": "package", "version": "version", "size": "Size", "kind": "apptype",
        "released": "releaseddate", "downloads": "number_downloads"}


def _source():
    s = str(C.load_config()["app"].get("store_source") or DEFAULT_SOURCE).strip().rstrip("/")
    if not re.match(r"^https?://[^\s/]+", s):
        raise ValueError("the store source must be an http(s) address")
    return s


def _db_path():
    d = F.DATA / "cache"
    d.mkdir(parents=True, exist_ok=True)
    return d / "store.db"


def _json_path():
    return _db_path().with_name("store.json")    # the web catalog, already converted to our items


def _cached():
    """The cached catalog file (web catalog wins: it's what a refresh keeps)."""
    j = _json_path()
    return j if j.exists() else _db_path()


def _http_url(u, public_only=False):
    u = str(u or "").strip()
    if not re.match(r"^https?://[^\s]+$", u):
        return ""
    if public_only:
        # images load in your browser: never let a catalog point it at this PC or
        # at devices on your home network (router pages, the console itself)
        if "\\" in u or "%" in u.split("/", 3)[2]:
            return ""      # browsers read "\" as "/" and decode %xx in hosts: parsers disagree, so refuse
        try:
            host = (urllib.parse.urlsplit(u).hostname or "").lower().rstrip(".")
        except ValueError:
            return ""
        if not re.fullmatch(r"[a-z0-9.\-\[\]:]+", host, re.ASCII):
            return ""      # non-ASCII hosts (e.g. full-width digits) are mapped by browsers; real ones use punycode
        if not host or host == "localhost" or host.endswith((".local", ".localhost", ".lan", ".home", ".internal")):
            return ""
        last = host.rsplit(".", 1)[-1]
        if re.fullmatch(r"(0x[0-9a-f]*|[0-9]+)", last):
            # a numeric host: browsers also accept short forms (127.1, 3232235777,
            # 0x7f.0.0.1) that ip_address() doesn't, so parse it the way they do
            try:
                ip = ipaddress.IPv4Address(socket.inet_aton(host))
            except (OSError, ValueError):
                return ""                          # odd numeric host: not worth the risk
        else:
            try:
                ip = ipaddress.ip_address(host.strip("[]"))
            except ValueError:
                return u                           # an ordinary host name
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_unspecified \
                or ip.is_multicast:
            return ""
    return u


def read_catalog(path):
    """Rows of the 'homebrews' table as dicts (only the columns we use)."""
    con = sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True)
    deadline = time.time() + 5
    # a catalog is a file from the internet: no triggers/views from it, and stop
    # any query that runs too long (e.g. a view built to never finish)
    con.set_progress_handler(lambda: 1 if time.time() > deadline else 0, 10000)
    try:
        con.execute("PRAGMA trusted_schema=OFF")
        kind = con.execute("SELECT type FROM sqlite_master WHERE name='homebrews'").fetchone()
        if not kind or kind[0] != "table":
            raise ValueError("not a store catalog (no 'homebrews' table)")
        cols = {r[1] for r in con.execute("PRAGMA table_info(homebrews)")}
        sel = [f'"{src}"' if src in cols else "NULL" for src in WANT.values()]
        rows = con.execute(f"SELECT {', '.join(sel)} FROM homebrews LIMIT 5000").fetchall()
    except sqlite3.OperationalError as e:
        raise ValueError(f"the catalog couldn't be read ({e})")
    finally:
        con.close()
    out = []
    for r in rows:
        d = dict(zip(WANT.keys(), r))
        d = {k: ("" if v is None else str(v)) for k, v in d.items()}
        d["image"], d["package"] = _http_url(d["image"], public_only=True), _http_url(d["package"])
        d["name"] = d["name"][:120] or d["id"]
        d["desc"] = d["desc"][:600]
        if d["id"] and d["package"]:
            out.append(d)
    return out


class _NotWebCatalog(Exception):
    """The source has no web catalog: try a store.db instead."""


def parse_web_catalog(data, src):
    """PKG-Zone's /api/v1/catalog ({"items": [...]}) as our items. PS4 apps
    only; every field is checked, since it's data from the internet."""
    if not isinstance(data, dict) or not isinstance(data.get("items"), list):
        raise _NotWebCatalog()
    out = []
    for a in data["items"][:MAX_ITEMS]:
        if not isinstance(a, dict):
            continue
        tid = str(a.get("titleId") or "")
        consoles = a.get("consoles") if isinstance(a.get("consoles"), list) else []
        if not re.fullmatch(r"[A-Z]{4}\d{5}", tid) or "ps4" not in consoles:
            continue
        latest = a.get("latest") if isinstance(a.get("latest"), dict) else {}
        ps4 = latest.get("ps4") if isinstance(latest.get("ps4"), dict) else {}
        cover = a.get("cover")
        image = _http_url(urllib.parse.urljoin(src + "/", cover), public_only=True) \
            if isinstance(cover, str) and cover else ""
        s = lambda v, n: ("" if v is None or isinstance(v, (dict, list)) else str(v))[:n]
        out.append({"id": tid, "name": s(a.get("name"), 120) or tid, "author": s(a.get("author"), 80),
                    "desc": s(a.get("description"), 600), "image": image,
                    "package": f"{src}/download/ps4/{tid}/latest",
                    "version": s(ps4.get("version"), 20), "size": s(ps4.get("sizeLabel"), 20),
                    "kind": s(a.get("categoryLabel") or a.get("category"), 40),
                    "released": s(a.get("updatedAt"), 10), "downloads": ""})
    return out


def _fetch(url, tmp):
    req = urllib.request.Request(url, headers={"User-Agent": "ps-homebrew-dashboard"})
    got, deadline = 0, time.time() + 180          # a whole download, not just each read
    with urllib.request.urlopen(req, timeout=30) as r, open(tmp, "wb") as f:
        while True:
            if time.time() > deadline:
                raise ValueError("the download took too long; stopped")
            chunk = r.read(1 << 20)
            if not chunk:
                break
            got += len(chunk)
            if got > MAX_DB:
                raise ValueError("the catalog is unexpectedly large; stopped")
            f.write(chunk)


def _download_web(src, dest):
    tmp = dest.with_suffix(".part")
    try:
        try:
            _fetch(f"{src}/api/v1/catalog", tmp)
        except urllib.error.HTTPError as e:
            if e.code in (404, 405, 410):
                raise _NotWebCatalog()
            raise
        try:
            data = json.loads(tmp.read_bytes().decode("utf-8-sig"))
        except ValueError:                         # e.g. an HTML page: not a web catalog
            raise _NotWebCatalog()
        items = parse_web_catalog(data, src)
        C.atomic_write_json(dest, {"source": src, "items": items})
    finally:
        tmp.unlink(missing_ok=True)


def read_any(path):
    if path.suffix == ".json":
        with open(path, encoding="utf-8") as f:
            items = json.load(f).get("items")
        if not isinstance(items, list):
            raise ValueError("not a catalog")
        return [i for i in items if isinstance(i, dict) and i.get("id") and i.get("package")]
    return read_catalog(path)


def _download(url, dest):
    tmp = dest.with_suffix(".part")
    try:
        _fetch(url, tmp)
        with open(tmp, "rb") as f:
            if f.read(16) != b"SQLite format 3\x00":
                raise ValueError("the store source didn't send a catalog database")
        read_catalog(tmp)                          # must be readable before it replaces the old one
        tmp.replace(dest)
    finally:
        tmp.unlink(missing_ok=True)


@bp.get("/api/store")
def api_store():
    """The catalog. ?refresh=1 downloads it from the store source first."""
    try:
        src = _source()
    except ValueError as e:
        return F.err(str(e))
    with _lock:
        path = _cached()
        if request.args.get("refresh") or not path.exists():
            if not request.args.get("refresh"):
                return jsonify({"ok": True, "items": [], "source": src, "loaded": False})
            try:
                try:
                    _download_web(src, _json_path())
                    _db_path().unlink(missing_ok=True)
                except _NotWebCatalog:
                    _download(f"{src}/store.db", _db_path())
                    _json_path().unlink(missing_ok=True)
                path = _cached()
            except urllib.error.HTTPError as e:
                if e.code in (401, 403):
                    return F.err(f"{src} refused the download (HTTP {e.code}): the site is behind a bot check "
                                 f"that blocks downloads like this one. Enter another store address in "
                                 f"Settings → Store source (or leave it empty for {DEFAULT_SOURCE}).", 502)
                return F.err(f"couldn't load the catalog from {src}: {e}", 502)
            except Exception as e:
                return F.err(f"couldn't load the catalog from {src}: {e}", 502)
        try:
            items = read_any(path)
        except Exception as e:
            return F.err(f"the cached catalog can't be read ({e}). Press Load catalog again.", 500)
    return jsonify({"ok": True, "items": items, "source": src, "loaded": True,
                    "updated": time.strftime("%Y-%m-%d %H:%M", time.localtime(path.stat().st_mtime))})


class _PublicRedirects(urllib.request.HTTPRedirectHandler):
    """Follow a download's redirects only to public internet addresses."""
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not _http_url(newurl, public_only=True):
            raise ValueError("the download was redirected to a local address; stopped")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _public_socket(address, *args, **kwargs):
    """socket.create_connection, but only to a public internet address. Checked on
    the address actually connected to, so a host name that resolves (or later
    re-resolves) to this PC or the home network is refused too."""
    sock = socket.create_connection(address, *args, **kwargs)
    try:
        ip = ipaddress.ip_address(sock.getpeername()[0].split("%", 1)[0])
        if getattr(ip, "ipv4_mapped", None):
            ip = ip.ipv4_mapped
        if not ip.is_global:
            raise OSError("that address is on this PC or your home network; refused")
    except BaseException:
        sock.close()
        raise
    return sock


class _PublicHTTPConnection(http.client.HTTPConnection):
    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        self._create_connection = _public_socket


class _PublicHTTPSConnection(http.client.HTTPSConnection):
    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        self._create_connection = _public_socket


class _PublicHTTPHandler(urllib.request.HTTPHandler):
    def http_open(self, req):
        return self.do_open(_PublicHTTPConnection, req)


class _PublicHTTPSHandler(urllib.request.HTTPSHandler):
    def https_open(self, req):
        return self.do_open(_PublicHTTPSConnection, req, context=self._context)


def public_opener():
    """An opener for downloads this PC makes from catalog links: public addresses
    only (first request and every redirect), no proxies from the environment."""
    return urllib.request.build_opener(urllib.request.ProxyHandler({}), _PublicRedirects,
                                       _PublicHTTPHandler, _PublicHTTPSHandler)


_dl_lock = threading.Lock()


def _pkg_folder():
    dirs = [d for d in C.load_config()["ps4"].get("pkg_dirs", []) if d]
    if not dirs:
        raise ValueError("set a package folder in Settings first (Packages → folders on this PC)")
    from pathlib import Path
    p = Path(dirs[0])
    if not p.is_dir():
        raise ValueError(f"the package folder {p} doesn't exist")
    return p


@bp.post("/api/store/download")
def api_store_download():
    """Download a store item's .pkg into the first package folder (Packages page),
    so it can be sent to the console without Remote Package Installer. Streams
    progress; closing the page stops the download and removes the partial file."""
    iid = str((request.get_json(force=True, silent=True) or {}).get("id", ""))
    with _lock:
        path = _cached()
        if not path.exists():
            return F.err("load the catalog first")
        try:
            item = next((i for i in read_any(path) if i["id"] == iid), None)
        except Exception as e:
            return F.err(f"the cached catalog can't be read ({e}). Press Reload catalog.", 500)
    if not item:
        return F.err("that item isn't in the catalog", 404)
    if not _http_url(item["package"], public_only=True):
        return F.err("this item's download address isn't a public internet address")
    try:
        folder = _pkg_folder()
    except ValueError as e:
        return F.err(str(e))
    if not _dl_lock.acquire(blocking=False):
        return F.err("another store download is running; wait for it to finish", 409)
    safe = re.sub(r"[^A-Za-z0-9._-]+", "_", f"{item['id']}_v{item['version'] or 'latest'}")[:80]
    dest = folder / f"{safe}.pkg"
    tmp = folder / f"{safe}.pkg.part"
    opener = public_opener()
    try:
        r = opener.open(urllib.request.Request(item["package"], headers={"User-Agent": "ps-homebrew-dashboard"}),
                        timeout=30)
    except Exception as e:
        _dl_lock.release()
        return F.err(f"couldn't start the download: {e}", 502)
    try:
        total = max(0, int(r.headers.get("Content-Length") or 0))
    except ValueError:
        total = 0                                  # a junk header: just no progress percentage
    done = []

    def finish():
        if not done:
            done.append(1)
            r.close()
            tmp.unlink(missing_ok=True)
            _dl_lock.release()

    def gen():
        got, last = 0, 0.0
        try:
            yield F.jl({"name": item["name"], "total": total, "file": str(dest)})
            with open(tmp, "wb") as f:
                head = b""
                while True:
                    chunk = r.read(1 << 20)
                    if not chunk:
                        break
                    if len(head) < 4:
                        head += chunk[:4 - len(head)]
                        if len(head) >= 4 and head != b"\x7fCNT":
                            yield F.jl({"error": "that download isn't a PS4 package; stopped"})
                            return
                    f.write(chunk)
                    got += len(chunk)
                    if time.time() - last > 0.5:
                        last = time.time()
                        yield F.jl({"got": got, "total": total})
            if total and got != total:
                yield F.jl({"error": f"the download ended early ({got} of {total} bytes)"})
                return
            if got < 4:
                yield F.jl({"error": "the download was empty"})
                return
            tmp.replace(dest)
            F.log_event("package", f"store download: {item['name']} {item['version']} -> {dest}")
            yield F.jl({"finished": True, "got": got, "file": str(dest), "name": dest.name})
        except Exception as e:
            yield F.jl({"error": f"download failed: {e}"})
        finally:
            finish()

    resp = F.ndjson(gen())
    resp.call_on_close(finish)
    return resp


@bp.post("/api/store/install")
def api_store_install():
    """Ask Remote Package Installer to download an item straight from the store."""
    data = request.get_json(force=True, silent=True) or {}
    iid = str(data.get("id", ""))
    with _lock:                                    # not while a refresh is replacing the file
        path = _cached()
        if not path.exists():
            return F.err("load the catalog first")
        try:
            item = next((i for i in read_any(path) if i["id"] == iid), None)
        except Exception as e:
            return F.err(f"the cached catalog can't be read ({e}). Press Reload catalog.", 500)
    if not item:
        return F.err("that item isn't in the catalog", 404)
    console = C.tgt_cfg("ps4")["ip"]
    if not C.probe_port(console, R.RPI_PORT):
        return F.err("Remote Package Installer isn't running on the PS4. Start it, or download the "
                     "package and use the Packages page.", 502)
    try:
        d = R.rpi_call(console, "/api/install", {"type": "direct", "packages": [item["package"]]}, timeout=30)
    except Exception as e:
        return F.err(f"couldn't reach the installer: {e}", 502)
    if d.get("status") != "success":
        return F.err(f"the installer said: {R.rpi_error(d)}", 502)
    tid = int(d.get("task_id", -1))
    key = R.add_task(console, tid, {"name": item["name"], "token": None, "started": time.time()})
    F.log_event("package", f"store install started: {item['name']} {item['version']} (task {tid})")
    return jsonify({"ok": True, "task_id": key, "name": item["name"]})


def init(app):
    app.register_blueprint(bp)
