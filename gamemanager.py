"""Game manager: uninstall games / updates (via Remote Package Installer) and
check Sony's public update server for newer versions of installed games.

The update check only runs when asked (it sends the game IDs to Sony's
update server, a plain HTTPS request from this PC that carries nothing
about the console). It is the same public lookup PS4 update tools use: the
URL contains an HMAC-SHA256 of "np_<TITLEID>" with a published key.
"""
import concurrent.futures
import hashlib
import hmac
import re
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET

from flask import Blueprint, jsonify, request

import features as F
import remoteinstall as R

bp = Blueprint("gamemanager", __name__)
C = F.C

UPDATE_KEY = bytes.fromhex("AD62E37F905E06BC19593142281C112CEC0E7EC3E97EFDCAEFCDBAAFA6378D84")
PS4_ID = re.compile(r"^CUSA\d{5}$")
_cache = {}                 # title id -> (time, result)
CACHE_SECS = 6 * 3600


def update_url(title_id):
    # Plain HTTP on purpose: the HTTPS side of this server uses Sony's own
    # certificate authority, which isn't trusted outside the console. The
    # reply is public version info; nothing private is sent or received.
    tid = title_id.upper()
    h = hmac.new(UPDATE_KEY, f"np_{tid}".encode(), hashlib.sha256).hexdigest()
    return f"http://gs-sec.ww.np.dl.playstation.net/plo/np/{tid}/{h}/{tid}-ver.xml"


def fw_from_system_ver(v):
    """0x09008000 / "151027712" -> "9.00" (BCD major.minor in the top bytes)."""
    try:
        n = int(str(v), 0)
    except ValueError:
        return ""
    return f"{(n >> 24) & 0xFF:x}.{(n >> 16) & 0xFF:02x}" if n else ""


def parse_update_xml(text):
    root = ET.fromstring(text)
    pkg = root.find(".//tag/package")
    if pkg is None:
        pkg = root.find(".//package")
    if pkg is None:
        return None
    title = pkg.findtext(".//paramsfo/title") or ""
    return {"version": pkg.get("version", ""), "size": int(pkg.get("size") or 0),
            "fw": fw_from_system_ver(pkg.get("system_ver", "0")), "title": title}


def check_one(title_id, timeout=10):
    hit = _cache.get(title_id)
    if hit and time.time() - hit[0] < CACHE_SECS:
        return hit[1]
    req = urllib.request.Request(update_url(title_id), headers={"User-Agent": "Mozilla/5.0"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            res = parse_update_xml(r.read().decode("utf-8", "replace")) or {"none": True}
    except urllib.error.HTTPError as e:
        if e.code == 404:
            res = {"none": True}                       # no updates published for this title
        else:
            raise
    except ET.ParseError:
        res = {"none": True}
    _cache[title_id] = (time.time(), res)
    return res


def _vt(v):
    return tuple(int(x) for x in re.findall(r"\d+", v or "")) or (0,)


@bp.post("/api/games/updates")
def api_games_updates():
    """Ask Sony's update server about each installed PS4 game (CUSA IDs only)."""
    data = request.get_json(force=True, silent=True) or {}
    if data.get("target", "ps4") != "ps4":
        return F.err("the update check is for PS4 games")
    games = [g for g in data.get("games", []) if isinstance(g, dict) and PS4_ID.match(str(g.get("id", "")))][:300]
    if not games:
        return jsonify({"ok": True, "results": {}})
    fw = C.tgt_cfg("ps4").get("firmware", "")

    def one(g):
        for attempt in (1, 2):                          # one retry: the update server is sometimes slow
            try:
                u = check_one(g["id"])
                break
            except Exception as e:
                if attempt == 2:
                    return g["id"], {"error": f"couldn't check: {e}"}
                time.sleep(1)
        if u.get("none"):
            return g["id"], {"latest": "", "newer": False}
        have = str(g.get("version") or "")
        newer = _vt(u["version"]) > _vt(have)
        res = {"latest": u["version"], "size": u["size"], "fw": u["fw"], "newer": newer}
        if newer and fw and u["fw"] and _vt(u["fw"]) > _vt(fw):
            res["needs_fw"] = True                      # the update needs newer firmware than the console
        return g["id"], res
    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as ex:
        results = dict(ex.map(one, games))
    n = sum(1 for r in results.values() if r.get("newer"))
    F.log_event("game", f"checked {len(results)} games for updates: {n} newer")
    return jsonify({"ok": True, "results": results})


@bp.post("/api/games/uninstall")
def api_games_uninstall():
    """Uninstall a game, or only its update, with Remote Package Installer."""
    data = request.get_json(force=True, silent=True) or {}
    if data.get("target", "ps4") != "ps4":            # RPI runs on the PS4; never act on the wrong console
        return F.err("uninstalling is only available for the PS4")
    tid, what = str(data.get("id", "")), data.get("what")
    if not re.fullmatch(r"[A-Z]{4}\d{5}", tid) or what not in ("game", "patch"):
        return F.err("pick a game and what to remove")
    console = C.tgt_cfg("ps4")["ip"]
    if not C.probe_port(console, R.RPI_PORT):
        return F.err("Remote Package Installer isn't running on the PS4. Start it, then try again "
                     "(or uninstall from the PS4's home screen).", 502)
    try:
        d = R.rpi_call(console, f"/api/uninstall_{what}", {"title_id": tid}, timeout=60)
    except Exception as e:
        return F.err(f"couldn't reach the installer: {e}", 502)
    if d.get("status") != "success":
        return F.err(f"the installer said: {R.rpi_error(d)}", 502)
    F.log_event("game", f"uninstalled {'the update of ' if what == 'patch' else ''}{tid}")
    return jsonify({"ok": True})


def init(app):
    app.register_blueprint(bp)
