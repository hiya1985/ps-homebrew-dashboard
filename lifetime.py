"""Stop the dashboard when its page is closed.

Each open dashboard page (this PC or a paired phone) says "I'm here" every
15 s and "bye" when it closes. When the last page has gone, the dashboard
waits a few seconds (a reload comes straight back) and then exits, so it
doesn't keep running in the background.

It never stops in the middle of a job: an upload/download/scan still
streaming, a remote install the console is downloading, or an automatic
save backup finishes first. It never stops if no page has opened yet
(e.g. started with --no-browser), and not at all when "Keep running in
the background" is on (needed for auto-send and automatic save backups).
"""
import os
import threading
import time

GRACE = 10              # seconds with no page before stopping (a reload is back well within this)
STALE = 90              # a visible page silent this long is gone (crash, killed tab)
HIDDEN_STALE = 3600     # a hidden page (phone locked, tab asleep) may be frozen by the browser
                        # for a long time without being closed: give it an hour

_lock = threading.Lock()
_pages = {}             # page id -> (last heartbeat, hidden)
_gone = {}              # page id -> when it said bye (a late "hidden" beacon must not revive it)
_state = {"seen": False, "empty_since": None, "inflight": 0, "stopping": False}


def heartbeat(page_id, hidden=False, revive=False):
    pid = str(page_id)[:40]
    now = time.time()
    with _lock:
        for k in [k for k, t in _gone.items() if now - t > 60]:
            _gone.pop(k, None)
        if pid in _gone and not revive:
            return              # a late heartbeat/beacon from a page that already said goodbye
        _gone.pop(pid, None)    # back/forward cache: the page really is open again
        _pages[pid] = (now, bool(hidden))
        _state["seen"] = True
        _state["empty_since"] = None


def bye(page_id):
    pid = str(page_id)[:40]
    with _lock:
        _pages.pop(pid, None)
        _gone[pid] = time.time()


_open = {}              # request id -> (path, started), for the counter and diagnostics


def request_started(rid=None, path=""):
    with _lock:
        _state["inflight"] += 1
        if rid is not None:
            _open[rid] = (path, time.time())


def request_finished(rid=None):
    with _lock:
        if rid is not None and _open.pop(rid, None) is None:
            return                  # already counted down (both hooks fired)
        _state["inflight"] = max(0, _state["inflight"] - 1)


def open_requests():
    with _lock:
        return [{"path": p, "secs": round(time.time() - t, 1)} for p, t in _open.values()]


def open_pages():
    now = time.time()
    with _lock:
        for k in [k for k, (t, hid) in _pages.items() if now - t > (HIDDEN_STALE if hid else STALE)]:
            _pages.pop(k, None)
        return len(_pages)


def watch(keep_running, busy, on_exit, poll=2.0, stop=None):
    """Background loop. keep_running() and busy() are checked each time.
    `stop` (a threading.Event) ends the loop (used by tests)."""
    stop = stop or threading.Event()

    def loop():
        while not stop.wait(poll):
            try:
                if not _state["seen"] or keep_running():
                    _state["empty_since"] = None
                    continue
                if open_pages():
                    continue
                now = time.time()
                with _lock:
                    if _state["empty_since"] is None:
                        _state["empty_since"] = now
                    waited = now - _state["empty_since"]
                    inflight = _state["inflight"]
                if waited < GRACE or inflight or busy():
                    continue
                _state["stopping"] = True
                on_exit()
                os._exit(0)
            except Exception:
                pass             # never let this thread take the dashboard down by accident
    t = threading.Thread(target=loop, name="lifetime", daemon=True)
    t.start()
    return t


def _reset():
    """For tests: forget all pages."""
    with _lock:
        _pages.clear()
        _gone.clear()
        _state.update(seen=False, empty_since=None, inflight=0, stopping=False)
        _open.clear()
