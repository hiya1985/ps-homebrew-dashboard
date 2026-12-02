"""GoldHEN game patches, cheat downloads and the trophy viewer.

Game patches (GoldHEN's game_patch plugin):
    /data/GoldHEN/patches/xml/<TITLEID>.xml      the patches for one game
    /data/GoldHEN/patches/settings/0x<hash>.txt  "1" = on, "0" = off (one per patch)
The patch database is the patch1.zip release of the PS-Game-Patch project on
GitHub. It's only downloaded when you press the button, then cached in
data/cache/patches. A patch's settings file name is a djb2 hash of its
title, name, app version, xml path and elf, the same way the plugin does it.

Cheats: the GoldHEN cheat repository on GitHub (json/<TITLEID>_<VER>.json),
saved to /data/GoldHEN/cheats/json on the console.

Trophies: /user/home/<user>/trophy/db/trophy_local.db is a plain SQLite file.
It's copied to this PC and read there (read-only, the console's copy is never
changed).
"""
import ftplib
import io
import json
import re
import sqlite3
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import xml.etree.ElementTree as ET
import zipfile

from flask import Blueprint, jsonify, request

import features as F

bp = Blueprint("ghextras", __name__)
C = F.C

TITLE_RE = re.compile(r"^[A-Z]{4}\d{5}$")
PATCH_ZIP_URL = "https://github.com/illusionyy/PS-Game-Patch/releases/latest/download/patch1.zip"
PATCH_XML_DIR = "/data/GoldHEN/patches/xml"
PATCH_SET_DIR = "/data/GoldHEN/patches/settings"
PATCH_PLUGIN = "/data/GoldHEN/plugins/game_patch.prx"
# the path the plugin hashes; GoldHEN may name the same folder either way
XML_PATH_CANDIDATES = ("/data/GoldHEN/patches/xml/{}.xml", "/user/data/GoldHEN/patches/xml/{}.xml")
CHEAT_RAW = "https://raw.githubusercontent.com/GoldHEN/GoldHEN_Cheat_Repository/main/"
CHEAT_DIR = "/data/GoldHEN/cheats/json"
CHEAT_FILE_RE = re.compile(r"^([A-Z]{4}\d{5})_(\d{2}\.\d{2})(?:_[A-Za-z0-9_.\-]{1,40})?\.json$")
ALLOWED_HOSTS = ("github.com", "raw.githubusercontent.com", "objects.githubusercontent.com",
                 "release-assets.githubusercontent.com", "codeload.github.com")
MAX_ZIP = 100 * 1024 * 1024
MAX_XML = 4 * 1024 * 1024
MAX_TROPHY_DB = 64 * 1024 * 1024
UA = {"User-Agent": "ps-homebrew-dashboard"}
_dl_lock = threading.Lock()
GRADES = {1: "platinum", 2: "gold", 3: "silver", 4: "bronze"}


# ----------------------------------------------------------------- downloads
def _host_ok(url):
    u = urllib.parse.urlsplit(url)
    return u.scheme == "https" and (u.hostname or "") in ALLOWED_HOSTS


class _GithubOnly(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not _host_ok(newurl):
            raise ValueError("the download was redirected away from GitHub; stopped")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _get(url, limit, timeout=30):
    """Bytes of a GitHub URL (HTTPS, GitHub hosts only, at most `limit` bytes)."""
    if not _host_ok(url):
        raise ValueError("not a GitHub address")
    opener = urllib.request.build_opener(_GithubOnly)
    with opener.open(urllib.request.Request(url, headers=UA), timeout=timeout) as r:
        buf = bytearray()
        while True:
            chunk = r.read(1 << 20)
            if not chunk:
                break
            buf += chunk
            if len(buf) > limit:
                raise ValueError("the download is unexpectedly large")
    return bytes(buf)


def _cache_dir(*sub):
    d = F.DATA / "cache"
    for s in sub:
        d = d / s
    d.mkdir(parents=True, exist_ok=True)
    return d


# ----------------------------------------------------------------- patches
def djb2(s):
    h = 5381
    for b in s.encode("utf-8"):
        h = ((h * 33) ^ b) & 0xFFFFFFFFFFFFFFFF
    return h


def patch_hash(meta, xml_path):
    return djb2(f"{meta['title']}{meta['name']}{meta['app_ver']}{xml_path}{meta['app_elf']}")


def parse_patch_xml(blob):
    """[{title, name, note, author, patch_ver, app_ver, app_elf, lines}] of a patch xml."""
    if len(blob) > MAX_XML:
        raise ValueError("patch file too large")
    if b"<!DOCTYPE" in blob[:4096].upper() or b"<!ENTITY" in blob.upper():
        raise ValueError("patch file has a DTD; refused")
    root = ET.fromstring(blob)
    out = []
    for m in root.iter("Metadata"):
        a = m.attrib
        lines = sum(1 for pl in m.iter("PatchList") for _ in pl.iter("Line"))
        out.append({"title": a.get("Title", ""), "name": a.get("Name", ""), "note": a.get("Note", ""),
                    "author": a.get("Author", ""), "patch_ver": a.get("PatchVer", ""),
                    "app_ver": a.get("AppVer", ""), "app_elf": a.get("AppElf", ""), "lines": lines})
    return out


def _zip_path():
    return _cache_dir("patches") / "patch1.zip"


def _zip_xml(tid):
    """The patch xml for a title from the cached database, or None."""
    p = _zip_path()
    if not p.exists():
        return None
    with zipfile.ZipFile(p) as z:
        for name in (f"patches/xml/{tid}.xml", f"patches/xml_orbis/{tid}.xml"):
            try:
                info = z.getinfo(name)
            except KeyError:
                continue
            if info.file_size > MAX_XML:
                return None
            return z.read(info)
    return None


def _zip_titles():
    p = _zip_path()
    if not p.exists():
        return set()
    with zipfile.ZipFile(p) as z:
        return {m[1] for n in z.namelist() if (m := re.fullmatch(r"patches/xml/([A-Z]{4}\d{5})\.xml", n))}


def _ftp_read(ftp, path, limit):
    buf = io.BytesIO()

    def put(b):
        if buf.tell() + len(b) > limit:
            raise ValueError(f"{path} is too large")
        buf.write(b)
    try:
        ftp.retrbinary(f"RETR {path}", put)
    except ftplib.error_perm:
        return None                          # not there
    return buf.getvalue()


def _mkdirs(ftp, path):
    acc = ""
    for part in path.strip("/").split("/"):
        acc += "/" + part
        try:
            ftp.mkd(acc)
        except ftplib.all_errors:
            pass


def _target():
    t = (request.get_json(silent=True) or {}).get("target") if request.method == "POST" \
        else request.args.get("target")
    return "ps5" if t == "ps5" else "ps4"


def _title(raw):
    t = str(raw or "").upper()
    if not TITLE_RE.match(t):
        raise ValueError("bad title id")
    return t


def _patch_state(ftp, tid):
    """Patches for a game as the console has them, with each one's on/off state."""
    blob = _ftp_read(ftp, f"{PATCH_XML_DIR}/{tid}.xml", MAX_XML)
    metas = parse_patch_xml(blob) if blob else []
    settings = {e["name"] for e in F.ftp_ls_safe(ftp, PATCH_SET_DIR) or [] if e["type"] == "file"}
    # pick the xml path the plugin hashes: the one whose files the plugin already made
    best, best_hits = XML_PATH_CANDIDATES[0], -1
    for cand in XML_PATH_CANDIDATES:
        hits = sum(f"0x{patch_hash(m, cand.format(tid)):016x}.txt" in settings for m in metas)
        if hits > best_hits:
            best, best_hits = cand, hits
    out = []
    for m in metas:
        h = f"0x{patch_hash(m, best.format(tid)):016x}"
        on = None
        if f"{h}.txt" in settings:
            raw = _ftp_read(ftp, f"{PATCH_SET_DIR}/{h}.txt", 64) or b""
            on = raw[:1] == b"1"
        out.append(dict(m, hash=h, enabled=bool(on), seen=on is not None))
    return blob, out, best_hits > 0


@bp.get("/api/patches")
def api_patches():
    """Patch database status, or one game's patches (?title=CUSA12345)."""
    tid = request.args.get("title")
    p = _zip_path()
    db = {"have": p.exists(), "date": p.stat().st_mtime if p.exists() else None}
    if not tid:
        try:
            return jsonify({"ok": True, "db": db, "titles": sorted(_zip_titles())})
        except zipfile.BadZipFile:
            p.unlink(missing_ok=True)
            return F.err("the cached patch database was damaged; download it again")
    try:
        tid = _title(tid)
    except ValueError as e:
        return F.err(e)
    try:
        _c, ftp = F.open_ftp(_target())
    except Exception as e:
        return F.err(e, 502)
    try:
        blob, patches, verified = _patch_state(ftp, tid)
        plugin = F.ftp_ls_safe(ftp, "/data/GoldHEN/plugins")
        has_plugin = any(e["name"] == "game_patch.prx" for e in plugin or [])
        latest = _zip_xml(tid)
        return jsonify({"ok": True, "db": db, "title": tid, "patches": patches, "on_console": blob is not None,
                        "in_db": latest is not None, "db_differs": latest is not None and latest != blob,
                        "verified": verified, "plugin": has_plugin})
    except (ftplib.all_errors, ValueError, ET.ParseError) as e:
        return F.err(f"couldn't read the patches: {e}", 502)
    finally:
        F.ftp_quit(ftp)


@bp.post("/api/patches/refresh")
def api_patches_refresh():
    """Download the latest patch database (patch1.zip from GitHub)."""
    if not _dl_lock.acquire(blocking=False):
        return F.err("a download is already running", 409)
    p = _zip_path()
    tmp = p.with_suffix(".part")
    try:
        blob = _get(PATCH_ZIP_URL, MAX_ZIP, timeout=60)
        tmp.write_bytes(blob)
        with zipfile.ZipFile(tmp) as z:
            n = sum(1 for x in z.namelist() if re.fullmatch(r"patches/xml/[A-Z]{4}\d{5}\.xml", x))
        if not n:
            raise ValueError("the download has no patches in it")
        tmp.replace(p)
        F.log_event("patches", f"patch database downloaded ({n} games)")
        return jsonify({"ok": True, "games": n, "date": p.stat().st_mtime})
    except (urllib.error.URLError, OSError, ValueError, zipfile.BadZipFile) as e:
        return F.err(f"couldn't download the patch database: {e}", 502)
    finally:
        tmp.unlink(missing_ok=True)
        _dl_lock.release()


@bp.post("/api/patches/install")
def api_patches_install():
    """Copy a game's patches from the database to the console."""
    d = request.get_json(force=True, silent=True) or {}
    try:
        tid = _title(d.get("title"))
        blob = _zip_xml(tid)
        if blob is None:
            return F.err("no patches for this game in the database (download or update it first)", 404)
        parse_patch_xml(blob)                     # only valid files go to the console
    except (ValueError, ET.ParseError, zipfile.BadZipFile) as e:
        return F.err(e)
    try:
        _c, ftp = F.open_ftp(_target())
    except Exception as e:
        return F.err(e, 502)
    try:
        _mkdirs(ftp, PATCH_XML_DIR)
        _mkdirs(ftp, PATCH_SET_DIR)
        ftp.storbinary(f"STOR {PATCH_XML_DIR}/{tid}.xml", io.BytesIO(blob))
        F.log_event("patches", f"patches for {tid} copied to the console")
        _b, patches, verified = _patch_state(ftp, tid)
        return jsonify({"ok": True, "patches": patches, "verified": verified})
    except (ftplib.all_errors, ValueError, ET.ParseError) as e:
        return F.err(f"couldn't copy the patches: {e}", 502)
    finally:
        F.ftp_quit(ftp)


@bp.post("/api/patches/set")
def api_patches_set():
    """Turn one patch on or off (writes its settings file)."""
    d = request.get_json(force=True, silent=True) or {}
    try:
        tid = _title(d.get("title"))
    except ValueError as e:
        return F.err(e)
    h = str(d.get("hash", ""))
    if not re.fullmatch(r"0x[0-9a-f]{16}", h):
        return F.err("bad patch id")
    try:
        _c, ftp = F.open_ftp(_target())
    except Exception as e:
        return F.err(e, 502)
    try:
        _b, patches, _v = _patch_state(ftp, tid)
        p = next((x for x in patches if x["hash"] == h), None)
        if not p:
            return F.err("that patch isn't in this game's patch file", 404)
        _mkdirs(ftp, PATCH_SET_DIR)
        on = bool(d.get("enabled"))
        ftp.storbinary(f"STOR {PATCH_SET_DIR}/{h}.txt", io.BytesIO(b"1\n" if on else b"0\n"))
        F.log_event("patches", f"{tid}: {p['name']} {'on' if on else 'off'}")
        return jsonify({"ok": True, "hash": h, "enabled": on})
    except (ftplib.all_errors, ValueError, ET.ParseError) as e:
        return F.err(f"couldn't change the patch: {e}", 502)
    finally:
        F.ftp_quit(ftp)


# ----------------------------------------------------------------- cheats
_index = {"at": 0, "items": {}}


def cheat_index(force=False):
    """{file: game title} from the repository's json.txt (cached 6 hours)."""
    path = _cache_dir() / "cheats_json.txt"
    if not force and _index["items"] and time.time() - _index["at"] < 6 * 3600:
        return _index["items"]
    text = None
    if not force and path.exists() and time.time() - path.stat().st_mtime < 6 * 3600:
        text = path.read_text("utf-8", "replace")
    if text is None:
        text = _get(CHEAT_RAW + "json.txt", 8 * 1024 * 1024).decode("utf-8", "replace")
        path.write_text(text, encoding="utf-8")
    items = {}
    for line in text.splitlines():
        f, _, title = line.partition("=")
        f = f.strip()
        if CHEAT_FILE_RE.match(f):
            items[f] = title.strip()
    _index.update(at=time.time(), items=items)
    return items


@bp.get("/api/cheatrepo")
def api_cheatrepo():
    """Cheat files in the GoldHEN repository for the given games (?ids=CUSA1,CUSA2)."""
    ids = {i for i in str(request.args.get("ids", "")).upper().split(",") if TITLE_RE.match(i)}
    try:
        idx = cheat_index(request.args.get("refresh") == "1")
    except (urllib.error.URLError, OSError, ValueError) as e:
        return F.err(f"couldn't load the cheat list: {e}", 502)
    on_console = set()
    if request.args.get("console") == "1":
        try:
            _c, ftp = F.open_ftp(_target())
        except Exception as e:
            return F.err(e, 502)
        try:
            on_console = {e["name"] for e in F.ftp_ls_safe(ftp, CHEAT_DIR) or [] if e["type"] == "file"}
        finally:
            F.ftp_quit(ftp)
    out = []
    for f, title in idx.items():
        m = CHEAT_FILE_RE.match(f)
        if m[1] in ids:
            out.append({"file": f, "id": m[1], "version": m[2], "title": title, "on_console": f in on_console})
    out.sort(key=lambda x: (x["id"], x["version"], x["file"]))
    return jsonify({"ok": True, "items": out, "total": len(idx)})


@bp.post("/api/cheatrepo/get")
def api_cheatrepo_get():
    """Download one cheat file from the repository and put it on the console."""
    d = request.get_json(force=True, silent=True) or {}
    f = str(d.get("file", ""))
    if not CHEAT_FILE_RE.match(f):
        return F.err("bad cheat file name")
    try:
        if f not in cheat_index():
            return F.err("that file isn't in the cheat repository", 404)
        blob = _get(CHEAT_RAW + "json/" + urllib.parse.quote(f), 2 * 1024 * 1024)
        data = json.loads(blob.decode("utf-8-sig"))
        if not isinstance(data, dict) or not isinstance(data.get("mods"), list):
            raise ValueError("not a GoldHEN cheat file")
    except (urllib.error.URLError, OSError, ValueError) as e:
        return F.err(f"couldn't download {f}: {e}", 502)
    try:
        _c, ftp = F.open_ftp(_target())
    except Exception as e:
        return F.err(e, 502)
    try:
        _mkdirs(ftp, CHEAT_DIR)
        ftp.storbinary(f"STOR {CHEAT_DIR}/{f}", io.BytesIO(blob))
        F.log_event("cheats", f"{f} downloaded to the console ({len(data['mods'])} cheats)")
        return jsonify({"ok": True, "file": f, "mods": len(data["mods"])})
    except ftplib.all_errors as e:
        return F.err(f"couldn't copy {f} to the console: {e}", 502)
    finally:
        F.ftp_quit(ftp)


# ----------------------------------------------------------------- trophies
def _trophy_copy(uid):
    return _cache_dir("trophies") / f"{uid}.db"


def _cols(db, table):
    return {r[1] for r in db.execute(f"PRAGMA table_info({table})")}


def read_trophy_titles(path):
    db = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    try:
        cols = _cols(db, "tbl_trophy_title")
        if not {"id", "title"} <= cols:
            raise ValueError("unexpected trophy database layout")
        want = [c for c in ("id", "trophy_title_id", "title", "trophy_num", "unlocked_trophy_num", "progress",
                            "unlocked_platinum_num", "unlocked_gold_num", "unlocked_silver_num",
                            "unlocked_bronze_num") if c in cols]
        where = " WHERE status = 0" if "status" in cols else ""
        rows = db.execute(f"SELECT {', '.join(want)} FROM tbl_trophy_title{where}").fetchall()
        return [dict(zip(want, r)) for r in rows]
    finally:
        db.close()


def read_trophies(path, title_id):
    db = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    try:
        cols = _cols(db, "tbl_trophy_flag")
        want = [c for c in ("trophyid", "groupid", "title", "description", "grade", "unlocked", "hidden",
                            "time_unlocked") if c in cols]
        if not {"trophyid", "title"} <= set(want):
            raise ValueError("unexpected trophy database layout")
        rows = db.execute(f"SELECT {', '.join(want)} FROM tbl_trophy_flag WHERE title_id = ? ORDER BY trophyid",
                          (int(title_id),)).fetchall()
        out = []
        for r in rows:
            t = dict(zip(want, r))
            t["grade"] = GRADES.get(t.get("grade"), "")
            t["unlocked"] = bool(t.get("unlocked"))
            if str(t.get("time_unlocked") or "").startswith("0001-"):
                t["time_unlocked"] = ""
            if t.get("hidden") and not t["unlocked"]:
                t["description"] = "(hidden trophy)"
            out.append(t)
        return out
    finally:
        db.close()


@bp.get("/api/trophies")
def api_trophies():
    """Users, and the chosen user's trophy list (copied from the console)."""
    if _target() != "ps4":
        return F.err("the trophy viewer is for the PS4")
    uid = request.args.get("user", "")
    try:
        _c, ftp = F.open_ftp("ps4")
    except Exception as e:
        return F.err(e, 502)
    try:
        users = F._usernames(ftp)
        if not users:
            return F.err("no users found on the console", 404)
        if uid not in users:
            uid = next(iter(users))
        blob = _ftp_read(ftp, f"/user/home/{uid}/trophy/db/trophy_local.db", MAX_TROPHY_DB)
    except (ftplib.all_errors, ValueError) as e:
        return F.err(f"couldn't read the trophies: {e}", 502)
    finally:
        F.ftp_quit(ftp)
    if not blob:
        return jsonify({"ok": True, "users": users, "user": uid, "titles": [],
                        "note": "this user has no trophy database yet"})
    if not blob.startswith(b"SQLite format 3\0"):
        return F.err("the trophy database isn't readable (not plain SQLite)", 502)
    path = _trophy_copy(uid)
    tmp = path.with_name(f"{path.stem}.{uuid.uuid4().hex[:8]}.part")
    try:
        tmp.write_bytes(blob)
        tmp.replace(path)
    except OSError as e:
        return F.err(f"couldn't save the trophy database on this PC: {e}", 502)
    finally:
        tmp.unlink(missing_ok=True)
    try:
        titles = read_trophy_titles(path)
    except (sqlite3.Error, ValueError) as e:
        return F.err(f"couldn't read the trophy database: {e}", 502)
    titles.sort(key=lambda t: str(t.get("title", "")).lower())
    return jsonify({"ok": True, "users": users, "user": uid, "titles": titles})


@bp.get("/api/trophies/list")
def api_trophies_list():
    """One game's trophies, from the copy the last /api/trophies made."""
    uid = request.args.get("user", "")
    if not F.SAFE_UID.match(uid):
        return F.err("bad user")
    try:
        tid = int(request.args.get("id", ""))
    except ValueError:
        return F.err("bad game id")
    path = _trophy_copy(uid)
    if not path.exists():
        return F.err("load the trophy list first", 404)
    try:
        return jsonify({"ok": True, "trophies": read_trophies(path, tid)})
    except (sqlite3.Error, ValueError) as e:
        return F.err(f"couldn't read the trophy database: {e}", 502)


def init(app):
    app.register_blueprint(bp)
