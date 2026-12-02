"""GoldHEN extras: plugin manager and live kernel log (klog).

Plugins: .prx files in /data/GoldHEN/plugins, loaded per /data/GoldHEN/plugins.ini:

    [default]                       <- every game
    /data/GoldHEN/plugins/game_patch.prx
    [CUSA00001]                     <- one game
    /data/GoldHEN/plugins/afr.prx
    ;/data/GoldHEN/plugins/x.prx    <- ';' = turned off (kept so it can come back)

Changes apply the next time a game starts ("load plugins" must be on in
GoldHEN's Plugins menu). Before every change the current plugins.ini is copied
to data/backups/goldhen/ on this PC.

Klog: GoldHEN streams the kernel log as plain text on port 3232 (etaHEN on
the PS5: 9081, off by default). Read-only.
"""
import ftplib
import io
import re
import socket
import time
from datetime import datetime

from flask import Blueprint, jsonify, request

import features as F

bp = Blueprint("goldhen", __name__)
C = F.C

PLUGIN_DIR = "/data/GoldHEN/plugins"
INI = "/data/GoldHEN/plugins.ini"
# any [..] line starts a new section (even one with a trailing comment, or a name
# we wouldn't write ourselves), so plugins are never edited under the wrong one
HEADER_RE = re.compile(r"^\s*\[([^\]]*)\]")
VALID_SECTION = re.compile(r"^[A-Za-z0-9_]{1,16}$")


def _header(line):
    m = HEADER_RE.match(line)
    return m[1].strip() if m else None
NAME_RE = re.compile(r"^[A-Za-z0-9_.\-]{1,64}\.prx$")
KLOG_PORT = {"ps4": 3232, "ps5": 9081}


# ----------------------------------------------------------------- plugins.ini
def parse_ini(text):
    """{section: {plugin path: enabled}} plus the order sections appear in."""
    sections, order, cur = {}, [], None
    for line in text.splitlines():
        name = _header(line)
        if name is not None:
            cur = name if VALID_SECTION.match(name) else None     # odd names: ignored, but still a boundary
            if cur and cur not in sections:
                sections[cur] = {}
                order.append(cur)
            continue
        s = line.strip()
        if not s or cur is None:
            continue
        enabled = not s.startswith(";")
        path = s.lstrip(";").strip()
        if path.startswith("/") and path.lower().endswith(".prx"):
            # a plugin listed twice: on wins
            sections[cur][path] = sections[cur].get(path, False) or enabled
    return sections, order


def set_plugin(text, section, path, enabled):
    """Turn one plugin on or off in one section, keeping everything else
    (comments, order, other sections) as it was."""
    lines = text.splitlines()
    # every block with this name (a file may repeat a [section]); parse_ini merges
    # them, so an edit must cover all of them or a toggle could silently do nothing
    blocks, cur = [], None
    for i, line in enumerate(lines):
        name = _header(line)
        if name is not None:
            if cur is not None:
                blocks.append((cur, i))
                cur = None
            if name == section:
                cur = i
    if cur is not None:
        blocks.append((cur, len(lines)))
    if not blocks:                                  # new section at the end
        if enabled:
            if lines and lines[-1].strip():
                lines.append("")
            lines += [f"[{section}]", path]
        return "\n".join(lines) + "\n"
    found = False
    for start, end in blocks:
        for i in range(start + 1, end):
            if lines[i].strip().lstrip(";").strip() == path:
                if found:                           # the plugin listed again: drop the extra line
                    lines[i] = None
                    continue
                found = True
                lines[i] = path if enabled else ";" + path
    if not found and enabled:
        start, end = blocks[0]
        insert = end
        while insert > start + 1 and not (lines[insert - 1] or "").strip():
            insert -= 1                             # before the blank lines that end the section
        lines.insert(insert, path)
    return "\n".join(l for l in lines if l is not None) + "\n"


def _read_ini(ftp):
    buf = io.BytesIO()
    try:
        ftp.retrbinary(f"RETR {INI}", buf.write)
    except ftplib.error_perm:
        return ""                                   # no plugins.ini yet
    return buf.getvalue().decode("utf-8-sig", "replace")     # a BOM would hide the first [section]


def _backup_ini(text):
    d = F.DATA / "backups" / "goldhen"
    d.mkdir(parents=True, exist_ok=True)
    (d / f"plugins.ini.{datetime.now():%Y%m%d-%H%M%S}").write_text(text, encoding="utf-8")
    olds = sorted(d.glob("plugins.ini.*"))
    for p in olds[:-30]:                            # keep the last 30 versions
        p.unlink(missing_ok=True)


def _write_ini(ftp, old, new):
    _backup_ini(old)
    ftp.storbinary(f"STOR {INI}", io.BytesIO(new.encode("utf-8")))


@bp.get("/api/plugins")
def api_plugins():
    try:
        _c, ftp = F.open_ftp(request.args.get("target", "ps4"))
    except Exception as e:
        return F.err(e, 502)
    try:
        ents = F.ftp_ls_safe(ftp, PLUGIN_DIR)
        if ents is None:
            return F.err("no /data/GoldHEN/plugins folder: is GoldHEN 2.3 or newer installed?", 404)
        files = [{"name": e["name"], "path": f"{PLUGIN_DIR}/{e['name']}", "size": e["size"]}
                 for e in ents if e["type"] == "file" and e["name"].lower().endswith(".prx")]
        text = _read_ini(ftp)
        sections, order = parse_ini(text)
        return jsonify({"ok": True, "plugins": sorted(files, key=lambda f: f["name"].lower()),
                        "sections": sections, "order": order, "ini": text})
    except ftplib.all_errors as e:
        return F.err(f"FTP error: {e}", 502)
    finally:
        F.ftp_quit(ftp)


@bp.post("/api/plugins/set")
def api_plugins_set():
    data = request.get_json(force=True, silent=True) or {}
    section = str(data.get("section", ""))
    name = str(data.get("plugin", ""))
    if not re.fullmatch(r"[A-Za-z0-9_]{1,16}", section) or not NAME_RE.match(name):
        return F.err("bad section or plugin name")
    path = f"{PLUGIN_DIR}/{name}"
    try:
        _c, ftp = F.open_ftp(data.get("target", "ps4"))
    except Exception as e:
        return F.err(e, 502)
    try:
        old = _read_ini(ftp)
        new = set_plugin(old, section, path, bool(data.get("enabled")))
        if new != old:
            _write_ini(ftp, old, new)
            F.log_event("plugin", f"{name} {'on' if data.get('enabled') else 'off'} for "
                                  f"{'all games' if section == 'default' else section}")
        sections, order = parse_ini(new)
        return jsonify({"ok": True, "sections": sections, "order": order})
    except ftplib.all_errors as e:
        return F.err(f"FTP error: {e}", 502)
    finally:
        F.ftp_quit(ftp)


@bp.post("/api/plugins/upload")
def api_plugins_upload():
    f = request.files.get("file")
    name = (f.filename if f else "") or ""
    if not f or not NAME_RE.match(name):
        return F.err("pick a .prx plugin (letters, numbers, - _ . only)")
    blob = f.read(16 * 1024 * 1024 + 1)
    if len(blob) > 16 * 1024 * 1024:
        return F.err("that's too big for a plugin")
    if not blob.startswith(b"\x7fELF"):
        return F.err("that isn't a PS4 plugin (.prx files are ELF files)")
    try:
        _c, ftp = F.open_ftp(request.form.get("target", "ps4"))
    except Exception as e:
        return F.err(e, 502)
    try:
        try:
            ftp.mkd(PLUGIN_DIR)
        except ftplib.error_perm:
            pass
        ftp.storbinary(f"STOR {PLUGIN_DIR}/{name}", io.BytesIO(blob))
        F.log_event("plugin", f"uploaded {name} ({len(blob)} bytes)")
        return jsonify({"ok": True, "name": name})
    except ftplib.all_errors as e:
        return F.err(f"upload failed: {e}", 502)
    finally:
        F.ftp_quit(ftp)


@bp.post("/api/plugins/delete")
def api_plugins_delete():
    """Delete a plugin file and its lines in plugins.ini."""
    data = request.get_json(force=True, silent=True) or {}
    name = str(data.get("plugin", ""))
    if not NAME_RE.match(name):
        return F.err("bad plugin name")
    path = f"{PLUGIN_DIR}/{name}"
    try:
        _c, ftp = F.open_ftp(data.get("target", "ps4"))
    except Exception as e:
        return F.err(e, 502)
    try:
        old = _read_ini(ftp)
        keep = [l for l in old.splitlines() if l.strip().lstrip(";").strip() != path]
        new = "\n".join(keep) + ("\n" if keep else "")
        if new != old and old:
            _write_ini(ftp, old, new)
        ftp.delete(path)
        F.log_event("plugin", f"deleted {name}")
        return jsonify({"ok": True})
    except ftplib.all_errors as e:
        return F.err(f"delete failed: {e}", 502)
    finally:
        F.ftp_quit(ftp)


# ----------------------------------------------------------------- klog
@bp.get("/api/klog")
def api_klog():
    """Stream the console's kernel log as NDJSON lines {"t", "line"}.
    A keep-alive goes out every 15 s, so a closed page ends the stream."""
    target = request.args.get("target", "ps4")
    if target not in KLOG_PORT:
        return F.err("unknown target")
    c = C.tgt_cfg(target)
    port = KLOG_PORT[target]
    try:
        sock = socket.create_connection((c["ip"], port), timeout=5)
    except OSError as e:
        hint = ("Is GoldHEN running? Its klog server is on port 3232." if target == "ps4"
                else "Turn on Klog in /data/etaHEN/config.ini (port 9081).")
        return F.err(f"couldn't connect to the kernel log ({c['ip']}:{port}): {e}. {hint}", 502)
    sock.settimeout(15)

    def gen():
        buf = b""
        try:
            yield F.jl({"connected": f"{c['ip']}:{port}"})
            while True:
                try:
                    chunk = sock.recv(65536)
                except socket.timeout:
                    yield F.jl({"alive": int(time.time())})     # also detects a closed page
                    continue
                if not chunk:
                    yield F.jl({"closed": "the console closed the log connection"})
                    return
                buf += chunk
                *lines, buf = buf.split(b"\n")
                if len(buf) > 65536:                            # a runaway line: flush it
                    lines.append(buf)
                    buf = b""
                if lines:
                    now = datetime.now().strftime("%H:%M:%S")
                    yield "".join(F.jl({"t": now, "line": l.decode("utf-8", "replace").rstrip("\r")})
                                  for l in lines)
        finally:
            sock.close()

    resp = F.ndjson(gen())
    resp.call_on_close(sock.close)
    return resp


def init(app):
    app.register_blueprint(bp)
