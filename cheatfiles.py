"""Cheat files: import GoldHEN (.json / .shn) and PS4 Cheater (.cht) cheats.

GoldHEN cheats are byte patches at offsets from the start of the game's
program ("eboot.bin"; PS4Debug calls the main program "executable").
Turning a cheat on writes its "on" bytes, off writes the original bytes.
Every patch goes through the editor's checked write: game check, code
confirmation, read-back, undo history. A file made for a different game
than the one running asks before writing.

PS4 Cheater .cht entries hold addresses from the session they were saved
in, so they are imported into Saved addresses (not written).

For offline, single-player use.
"""
import json
import re
import time
import uuid
import xml.etree.ElementTree as ET
from datetime import datetime

from flask import Blueprint, jsonify, request

import features as F

bp = Blueprint("cheatfiles", __name__)
C = F.C

MAX_FILE = 2 * 1024 * 1024
MAX_PATCH = 4096
CHT_TYPES = {"byte": "u8", "2 bytes": "u16", "4 bytes": "u32", "8 bytes": "u64",
             "float": "f32", "double": "f64", "string": "string", "hex": "hex", "bytes": "hex"}


def _dir():
    d = F.DATA / "cheatfiles"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _hex(s):
    s = re.sub(r"[\s\-]", "", str(s or ""))
    if s.lower().startswith("0x"):
        s = s[2:]
    if not s or len(s) % 2 or not re.fullmatch(r"[0-9a-fA-F]+", s) or len(s) // 2 > MAX_PATCH:
        raise ValueError(f"bad byte string {str(s)[:20]!r}")
    return s.upper()


def _off(s):
    s = str(s or "").strip()
    v = int(s, 16) if not s.lower().startswith("0x") else int(s, 0)
    if not 0 <= v < (1 << 40):
        raise ValueError("offset out of range")
    return v


# ----------------------------------------------------------------- parsers
def parse_goldhen_json(text):
    d = json.loads(text)
    if not isinstance(d, dict) or not isinstance(d.get("mods"), list):
        raise ValueError("not a GoldHEN cheat file (no mods)")
    mods, skipped = [], 0
    for m in d["mods"]:
        try:
            patches = [{"offset": _off(p["offset"]), "on": _hex(p["on"]), "off": _hex(p["off"])}
                       for p in m.get("memory", [])]
            if not patches:
                raise ValueError("empty")
            for p in patches:
                if len(p["on"]) != len(p["off"]):
                    raise ValueError("on/off differ in length")
            mods.append({"name": str(m.get("name", "cheat"))[:120], "patches": patches})
        except (KeyError, ValueError, TypeError, AttributeError):
            skipped += 1
    return {"title": str(d.get("name", ""))[:120], "title_id": str(d.get("id", ""))[:12],
            "version": str(d.get("version", ""))[:12], "process": str(d.get("process") or "eboot.bin")[:60],
            "credits": [str(c)[:60] for c in d.get("credits", [])][:10] if isinstance(d.get("credits"), list) else [],
            "mods": mods, "skipped": skipped}


def parse_shn(text):
    root = ET.fromstring(text)
    tr = root if root.tag == "Trainer" else root.find(".//Trainer")
    if tr is None:
        raise ValueError("not a GoldHEN .shn file (no <Trainer>)")
    mods, skipped = [], 0
    for ch in tr.iter("Cheat"):
        patches, bad = [], False
        for line in ch.iter("Cheatline"):
            sec = (line.findtext("Section") or "0").strip()
            if sec != "0":                     # only the main program's offsets are supported
                bad = True
                continue
            try:
                patches.append({"offset": _off(line.findtext("Offset")), "on": _hex(line.findtext("ValueOn")),
                                "off": _hex(line.findtext("ValueOff"))})
            except ValueError:
                bad = True
        if patches and not bad and all(len(p["on"]) == len(p["off"]) for p in patches):
            mods.append({"name": str(ch.get("Text", "cheat"))[:120], "patches": patches})
        else:
            skipped += 1
    return {"title": tr.get("Game", "")[:120], "title_id": tr.get("Cusa", "")[:12],
            "version": tr.get("Version", "")[:12], "process": tr.get("Process") or "eboot.bin",
            "credits": [tr.get("Moder")] if tr.get("Moder") else [], "mods": mods, "skipped": skipped}


def parse_cht(text):
    """PS4 Cheater: header 'ver|process|ID:CUSA..|VER:..|FM:..', data lines
    'data|section|offset|type|value|lock|desc|address'. Pointer lines are skipped."""
    lines = [l.strip() for l in text.splitlines() if l.strip()]
    if not lines:
        raise ValueError("empty file")
    head = lines[0].split("|")
    meta = {"process": head[1] if len(head) > 1 else "eboot.bin", "title_id": "", "version": ""}
    for h in head[2:]:
        if h.startswith("ID:"):
            meta["title_id"] = h[3:][:12]
        elif h.startswith("VER:"):
            meta["version"] = h[4:][:12]
    entries, skipped = [], 0
    for l in lines[1:]:
        f = l.split("|")
        if f[0] != "data" or len(f) < 8:
            skipped += 1
            continue
        vtype = CHT_TYPES.get(f[3].strip().lower())
        try:
            addr = int(f[7], 16)
        except ValueError:
            addr = None
        if not vtype or not addr:
            skipped += 1
            continue
        entries.append({"label": (f[6] or f"0x{addr:X}")[:60], "addr": f"0x{addr:X}", "type": vtype,
                        "value": f[4][:64]})
    return meta, entries, skipped


# ----------------------------------------------------------------- endpoints
def _list():
    out = []
    for p in sorted(_dir().glob("*.json")):
        d = C.read_json(p, None, expect=dict)
        if d:
            out.append({k: d.get(k) for k in ("id", "title", "title_id", "version", "process", "credits", "source")}
                       | {"mods": [{"name": m["name"], "patches": len(m["patches"])} for m in d.get("mods", [])]})
    return out


@bp.get("/api/cheatfiles")
def api_cheatfiles():
    return jsonify({"ok": True, "files": _list()})


@bp.post("/api/cheatfiles/import")
def api_cheatfiles_import():
    f = request.files.get("file")
    if not f:
        return F.err("pick a cheat file")
    name = f.filename or "cheat"
    blob = f.read(MAX_FILE + 1)
    if len(blob) > MAX_FILE:
        return F.err("that file is too big for a cheat file")
    text = blob.decode("utf-8-sig", "replace")
    ext = name.lower().rsplit(".", 1)[-1]
    try:
        if ext == "cht":
            pid = int(request.form.get("pid") or 0)
            meta, entries, skipped = parse_cht(text)
            if not entries:
                return F.err("no usable entries in this .cht file" + (f" ({skipped} skipped)" if skipped else ""))
            added = 0
            with F._cheat_lock:
                items = F.read_cheats()
                for e in entries:
                    items.append({"id": uuid.uuid4().hex[:8], "label": e["label"], "pid": pid, "addr": e["addr"],
                                  "type": e["type"], "frozen": False, "value": e["value"], "size": 0,
                                  "added": datetime.now().isoformat(timespec="seconds"), "source": name[:60]})
                    added += 1
                F.write_cheats(items)
            F.log_event("cheat", f"imported {added} entries from {name} into Saved addresses")
            return jsonify({"ok": True, "kind": "saved", "added": added, "skipped": skipped,
                            "message": f"{added} entries added to Saved addresses (PID {pid or '?'}). "
                                       "These addresses are from the session the file was made in: check them first."})
        if ext == "json":
            d = parse_goldhen_json(text)
        elif ext == "shn":
            d = parse_shn(text)
        else:
            return F.err("supported: GoldHEN .json / .shn and PS4 Cheater .cht")
    except (ValueError, ET.ParseError) as e:
        return F.err(f"couldn't read {name}: {e}")
    if not d["mods"]:
        return F.err("no usable cheats in this file" + (f" ({d['skipped']} skipped)" if d["skipped"] else ""))
    d["id"] = uuid.uuid4().hex[:10]
    d["source"] = name[:80]
    C.atomic_write_json(_dir() / f"{d['id']}.json", d)
    F.log_event("cheat", f"imported {len(d['mods'])} cheats for {d['title'] or d['title_id']} from {name}")
    return jsonify({"ok": True, "kind": "file", "id": d["id"], "mods": len(d["mods"]), "skipped": d["skipped"]})


@bp.post("/api/cheatfiles/delete")
def api_cheatfiles_delete():
    cid = str((request.get_json(force=True, silent=True) or {}).get("id", ""))
    if not re.fullmatch(r"[0-9a-f]{10}", cid):
        return F.err("bad id")
    (_dir() / f"{cid}.json").unlink(missing_ok=True)
    return jsonify({"ok": True})


async def _module_base(ps4, pid, process):
    names = {process.lower()}
    if process.lower() in ("eboot.bin", "executable"):
        names |= {"eboot.bin", "executable"}
    maps = list(await ps4.get_process_maps(pid) or [])
    starts = [m.start for m in maps if C.map_name(m).lower() in names and m.end - m.start < (1 << 36)]
    return min(starts) if starts else None


@bp.post("/api/cheatfiles/apply")
def api_cheatfiles_apply():
    """Turn one cheat on or off in a running game (checked writes)."""
    data = request.get_json(force=True, silent=True) or {}
    cid = str(data.get("id", ""))
    if not re.fullmatch(r"[0-9a-f]{10}", cid):
        return F.err("bad id")
    d = C.read_json(_dir() / f"{cid}.json", None, expect=dict)
    if not d:
        return F.err("cheat file not found", 404)
    try:
        pid = int(data.get("pid"))
        mod = d["mods"][int(data.get("mod"))]
    except (TypeError, ValueError, IndexError, KeyError):
        return F.err("pick a PID and a cheat")
    on = bool(data.get("on"))
    allow_code, allow_system = bool(data.get("allow_code")), bool(data.get("allow_system"))

    async def go():
        import pointers
        p = pointers._new_ps4()
        F._pinfo_cache.pop(pid, None)          # the game check must be current
        info = await F._proc_info(p, pid)
        if d.get("title_id") and info.get("title_id") != d["title_id"] and not data.get("allow_title"):
            running = info.get("title_id") or ""
            return {"ok": False, "need_confirm": "title",
                    "error": (f"PID {pid} is {running}, but this cheat file is for {d['title_id']}. "
                              if running else
                              f"Couldn't read which game PID {pid} is, and this cheat file is for {d['title_id']}. ")
                             + "Patching a different game will crash it."}
        base = await _module_base(p, pid, d.get("process") or "eboot.bin")
        if base is None:
            return {"ok": False, "error": f"PID {pid} has no '{d.get('process')}' loaded. Is the game running?"}
        # check every patch first (mapping, code, game), so a cheat is never left
        # half applied because a later patch needed a confirmation or was unmapped
        for patch in mod["patches"]:
            blob = bytes.fromhex(patch["on"] if on else patch["off"])
            res = await F._checked_write(p, pid, base + patch["offset"], blob, allow_code, allow_system,
                                         check_only=True)
            if not res["ok"]:
                res["done"] = []
                return res
        done = []
        for patch in mod["patches"]:
            blob = bytes.fromhex(patch["on"] if on else patch["off"])
            addr = base + patch["offset"]
            res = await F._checked_write(p, pid, addr, blob, allow_code, allow_system)
            if not res["ok"]:
                res["done"] = done
                return res
            done.append({"addr": addr, "res": res, "blob": blob})
        return {"ok": True, "done": done, "info": info}
    try:
        res = C.run_async(go(), 60)
    except Exception as e:
        return C.ps4dbg_err(e)
    # every successful patch goes into the write history (undo works)
    for w in res.get("done", []):
        r = w["res"]
        entry = {"id": uuid.uuid4().hex[:8], "t": datetime.now().isoformat(timespec="seconds"), "pid": pid,
                 "addr": f"0x{w['addr']:X}", "type": "hex", "old": r["old"].hex(), "new": r["new"].hex(),
                 "process": r["process"].get("name", ""), "title_id": r["process"].get("title_id", ""),
                 "undone": False}
        with F._write_lock:
            F.WRITES.append(entry)
            del F.WRITES[:-100]
    if not res["ok"]:
        out = {"ok": False, "error": res["error"], "applied": len(res.get("done", []))}
        if res.get("need_confirm"):
            out["need_confirm"] = res["need_confirm"]
        return jsonify(out), (409 if res.get("need_confirm") else 400)
    F.log_event("cheat", f"{'on' if on else 'off'}: {mod['name']} ({d.get('title') or d.get('title_id')}, PID {pid}, "
                         f"{len(res['done'])} patch{'es' if len(res['done']) != 1 else ''})")
    return jsonify({"ok": True, "applied": len(res["done"]), "on": on})


def init(app):
    app.register_blueprint(bp)
