"""Pointer scan: find a stable path to a value whose address changes every
time the game starts.

A game keeps most values on the heap, at a different address each run, but
the program (eboot.bin / "executable") and its libraries (.sprx/.prx) keep
pointers to that heap data at fixed offsets from where they are loaded. So
a value can usually be reached as

    address = read(read(module + offset) + o1) + o2 ...

1. Pointer map: read every writable region once and keep each 8-byte value
   that points into mapped memory (as two numpy arrays, sorted by value).
2. Search: walk backwards from the target address. A pointer whose value is
   at most `max_offset` below the target is one step; stop when the pointer
   itself lives inside a module.
3. Re-find: after a restart, follow a saved path in the new process.

Reads go through the dashboard's shared PS4Debug connection one 1 MB chunk at
a time, so other requests keep working during a scan.
"""
import threading
import time
import uuid

from flask import Blueprint, jsonify, request

import features as F

bp = Blueprint("pointers", __name__)
np = F.np
C = F.C

MAX_POINTERS = 25_000_000            # ~400 MB of numpy arrays at most
MAX_RESULTS = 2000
MAX_FRONTIER = 4000                  # nodes kept per level (the search fans out fast)
MAX_PER_TARGET = 200                 # pointers followed into a single target
SESSIONS = {}                        # id -> pointer map + last results (keep 2: they're big)
_lock = threading.Lock()


def _is_module(name):
    n = name.lower()
    return n in ("executable", "eboot.bin") or n.endswith((".sprx", ".prx", ".elf", ".self", ".bin"))


def _readable(m):
    return m.prot & 1 and C.map_name(m) != "stack guard" and m.end - m.start < (1 << 36)


def _module_table(maps):
    """name -> base (lowest start), and sorted (start, end, name) of module regions."""
    bases, ranges = {}, []
    for m in maps:
        name = C.map_name(m)
        if _readable(m) and _is_module(name):
            bases[name] = min(bases.get(name, m.start), m.start)
            ranges.append((m.start, m.end, name))
    ranges.sort()
    return bases, ranges


def _new_ps4():
    c = C.tgt_cfg("ps4")
    return C.ps4debug.PS4Debug(c["ip"], int(c.get("ps4debug_port") or 744))


# ----------------------------------------------------------------- pointer map
@bp.post("/api/ps4/pointers/map")
def api_pointer_map():
    """Build the pointer map of a process (NDJSON progress)."""
    data = request.get_json(force=True, silent=True) or {}
    try:
        pid = int(data.get("pid"))
    except (TypeError, ValueError):
        return F.err("PID must be a number")
    if np is None or C.ps4debug is None:
        return F.err("numpy and ps4debug are required")

    def gen():
        ps4 = _new_ps4()
        t0 = last = time.time()
        with _lock:
            SESSIONS.clear()        # one pointer map at a time: they can be hundreds of MB
        try:
            maps = list(C.run_async(ps4.get_process_maps(pid), 15) or [])
            readable = sorted((m for m in maps if _readable(m)), key=lambda m: m.start)
            if not readable:
                yield F.jl({"done": {"ok": False, "error": f"PID {pid} has no readable memory"}})
                return
            starts = np.array([m.start for m in readable], dtype=np.uint64)
            ends = np.array([m.end for m in readable], dtype=np.uint64)
            lo, hi = int(starts.min()), int(ends.max())
            # pointers can live in any writable region (heap, module data/bss)
            scan = [m for m in readable if m.prot & 2]
            total = sum(m.end - m.start for m in scan)
            done = 0
            got_a, got_v, count = [], [], 0
            for m in scan:
                a = m.start
                while a < m.end:
                    n = min(F.SCAN_CHUNK, m.end - a)
                    blob = C.run_async(ps4.read_memory(pid, a, n), 20)
                    if blob is not None:
                        b = bytes(blob)
                        k = len(b) // 8
                        if k:
                            v = np.frombuffer(b, dtype="<u8", count=k)
                            cand = np.nonzero((v >= lo) & (v < hi))[0]
                            if len(cand):
                                vv = v[cand]
                                # keep only values that land inside a readable region
                                i = np.searchsorted(starts, vv, side="right") - 1
                                ok = (i >= 0) & (vv < ends[np.maximum(i, 0)])
                                cand, vv = cand[ok], vv[ok]
                                got_a.append(np.uint64(a) + cand.astype(np.uint64) * np.uint64(8))
                                got_v.append(vv.copy())
                                count += len(cand)
                    a += n
                    done += n
                    if count > MAX_POINTERS:
                        break
                    now = time.time()
                    if now - last > 0.4:
                        last = now
                        yield F.jl({"progress": {"done": done, "total": total, "pointers": count,
                                                 "region": C.map_name(m), "secs": round(now - t0, 1)}})
                if count > MAX_POINTERS:
                    break
            addrs = np.concatenate(got_a) if got_a else np.array([], dtype=np.uint64)
            vals = np.concatenate(got_v) if got_v else np.array([], dtype=np.uint64)
            order = np.argsort(vals, kind="stable")
            bases, ranges = _module_table(maps)
            sid = uuid.uuid4().hex[:8]
            with _lock:
                SESSIONS[sid] = {"pid": pid, "addrs": addrs[order], "vals": vals[order], "bases": bases,
                                 "ranges": ranges, "created": time.time(), "results": []}
                for old in sorted(SESSIONS, key=lambda k: SESSIONS[k]["created"])[:-1]:
                    SESSIONS.pop(old, None)
            yield F.jl({"done": {"ok": True, "id": sid, "pointers": int(len(addrs)), "scanned": done,
                                 "modules": len(bases), "secs": round(time.time() - t0, 1),
                                 "truncated": count > MAX_POINTERS}})
        except GeneratorExit:
            raise
        except Exception as e:
            yield F.jl({"done": {"ok": False, "error": F._dbg_msg(e)}})

    return F.ndjson(gen())


# ----------------------------------------------------------------- search
def find_paths(addrs, vals, ranges, bases, target, max_depth=4, max_offset=0x1000):
    """Backward search from `target`. Returns [{"module", "offset", "offsets"}]
    where address = read(base+offset) + offsets[0], then read(...) + offsets[1] ..."""
    starts = [r[0] for r in ranges]

    def module_of(a):
        import bisect
        i = bisect.bisect_right(starts, a) - 1
        if i >= 0 and a < ranges[i][1]:
            return ranges[i][2]
        return None

    results, seen = [], set()
    # frontier: (address to reach, offsets from there to the target)
    frontier = [(int(target), [])]
    for _depth in range(max_depth):
        nxt = []
        for t, tail in frontier:
            lo_i = int(np.searchsorted(vals, np.uint64(max(t - max_offset, 0)), side="left"))
            hi_i = int(np.searchsorted(vals, np.uint64(t), side="right"))
            if hi_i - lo_i > MAX_PER_TARGET:          # a value everyone points near: keep the closest
                lo_i = hi_i - MAX_PER_TARGET
            for j in range(hi_i - 1, lo_i - 1, -1):    # closest (smallest offset) first
                a, v = int(addrs[j]), int(vals[j])
                offs = [t - v] + tail
                mod = module_of(a)
                if mod is not None:
                    key = (mod, a - bases[mod], tuple(offs))
                    if key not in seen:
                        seen.add(key)
                        results.append({"module": mod, "offset": a - bases[mod], "offsets": offs})
                        if len(results) >= MAX_RESULTS:
                            return results
                elif a not in seen:
                    seen.add(a)
                    nxt.append((a, offs))
        if not nxt:
            break
        frontier = nxt[:MAX_FRONTIER]
    # shortest paths and smallest offsets first: the ones most likely to survive a restart
    results.sort(key=lambda r: (len(r["offsets"]), sum(r["offsets"])))
    return results


@bp.post("/api/ps4/pointers/search")
def api_pointer_search():
    data = request.get_json(force=True, silent=True) or {}
    s = SESSIONS.get(data.get("id"))
    if not s:
        return F.err("pointer map expired. Build it again", 404)
    try:
        target = int(str(data.get("addr", "")).strip(), 0)
        depth = max(1, min(int(data.get("depth", 3)), 5))
        max_off = max(8, min(int(str(data.get("max_offset", "0x1000")), 0), 0x10000))
    except ValueError:
        return F.err("address, depth and max offset must be numbers")
    t0 = time.time()
    res = find_paths(s["addrs"], s["vals"], s["ranges"], s["bases"], target, depth, max_off)
    s["results"], s["target"] = res, target
    return jsonify({"ok": True, "count": len(res), "results": [_fmt(r) for r in res[:300]],
                    "secs": round(time.time() - t0, 2), "capped": len(res) >= MAX_RESULTS})


def _fmt(r):
    return {"module": r["module"], "offset": f"0x{r['offset']:X}", "offsets": [f"0x{o:X}" for o in r["offsets"]],
            "text": f"[{r['module']}+0x{r['offset']:X}]" + "".join(
                f" → +0x{o:X}" if i == len(r["offsets"]) - 1 else f" → [+0x{o:X}]"
                for i, o in enumerate(r["offsets"]))}


# ----------------------------------------------------------------- resolve / re-find
async def resolve(ps4, pid, chain, maps=None):
    """Follow a chain in a (possibly new) process. Returns the address or None."""
    if maps is None:
        maps = list(await ps4.get_process_maps(pid) or [])
    bases, _ = _module_table(maps)
    base = bases.get(chain["module"])
    if base is None:
        return None
    addr = base + int(chain["offset"])
    for o in chain["offsets"]:
        blob = await ps4.read_memory(pid, addr, 8)
        if blob is None or len(blob) < 8:
            return None
        addr = int.from_bytes(bytes(blob), "little") + int(o)
    return addr


def parse_chain(d):
    """Accept {"module", "offset", "offsets"} with hex strings or ints."""
    def num(x):
        return int(x, 0) if isinstance(x, str) else int(x)
    if not isinstance(d, dict) or not isinstance(d.get("offsets"), list) or not d.get("module"):
        raise ValueError("bad pointer path")
    chain = {"module": str(d["module"])[:80], "offset": num(d["offset"]), "offsets": [num(o) for o in d["offsets"]]}
    if not 1 <= len(chain["offsets"]) <= 8 or chain["offset"] < 0:
        raise ValueError("bad pointer path")
    return chain


@bp.post("/api/ps4/pointers/check")
def api_pointer_check():
    """Keep only the paths that still lead to `addr` in `pid` (e.g. after a
    restart, scan for the value again, then check the paths against it)."""
    data = request.get_json(force=True, silent=True) or {}
    s = SESSIONS.get(data.get("id"))
    if not s:
        return F.err("pointer map expired. Build it again", 404)
    try:
        pid = int(data.get("pid"))
        want = int(str(data.get("addr", "")).strip(), 0)
    except (TypeError, ValueError):
        return F.err("PID and address must be numbers")
    ps4 = _new_ps4()
    results = s["results"]

    async def go():
        maps = list(await ps4.get_process_maps(pid) or [])
        keep = []
        for r in results:
            try:
                if await resolve(ps4, pid, r, maps) == want:
                    keep.append(r)
            except Exception:
                pass
        return keep
    try:
        keep = C.run_async(go(), 120)
    except Exception as e:
        return C.ps4dbg_err(e)
    before = len(results)
    s["results"] = keep
    return jsonify({"ok": True, "before": before, "count": len(keep), "results": [_fmt(r) for r in keep[:300]]})


@bp.post("/api/ps4/pointers/resolve")
def api_pointer_resolve():
    data = request.get_json(force=True, silent=True) or {}
    try:
        pid = int(data.get("pid"))
        chain = parse_chain(data.get("chain"))
    except (TypeError, ValueError) as e:
        return F.err(str(e) or "bad input")
    try:
        addr = C.run_async(resolve(_new_ps4(), pid, chain), 15)
    except Exception as e:
        return C.ps4dbg_err(e)
    if addr is None:
        return F.err(f"the path doesn't resolve in PID {pid} ({chain['module']} not loaded, or a pointer is unreadable)", 404)
    return jsonify({"ok": True, "addr": f"0x{addr:X}"})


def init(app):
    app.register_blueprint(bp)
