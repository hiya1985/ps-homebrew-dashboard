"""Offline tests: no PS4 needed. They cover the safety rules and the bugs fixed
in the pre-release reviews, so a change that breaks one fails CI."""
import asyncio
import json
import socket
import threading
import time
import zipfile
from types import SimpleNamespace as NS

import pytest

import app as A
import features as F


# ---------------------------------------------------------------- basics
def test_page_and_config(client, base):
    assert client.get("/", base_url=base).status_code == 200
    r = client.get("/api/config", base_url=base).get_json()
    assert r["ok"] and r["version"] == A.VERSION
    assert r["config"]["app"]["setup_done"] is False          # fresh install -> first-run setup


def test_tools_lists(client, base):
    for t in ("ps4", "ps5"):
        assert client.get(f"/api/tools?target={t}", base_url=base).get_json()["tools"]
    assert client.get("/api/tools?target=xbox", base_url=base).status_code == 400


# ---------------------------------------------------------------- request guard
@pytest.mark.parametrize("kw", [
    {"base_url": "http://evil.example:8777"},                                   # DNS rebinding
    {"headers": {"Sec-Fetch-Site": "cross-site"}},                              # cross-site fetch
])
def test_guard_blocks_other_sites(client, base, kw):
    kw.setdefault("base_url", base)
    assert client.get("/api/config", **kw).status_code == 403


def test_guard_blocks_cross_origin_post(client, base):
    r = client.post("/api/config", base_url=base, json={}, headers={"Origin": "https://evil.example"})
    assert r.status_code == 403


# ---------------------------------------------------------------- settings validation
@pytest.mark.parametrize("body,needle", [
    ({"ps4": {"ip": "<img src=x>"}}, "IP"),
    ({"ps4": {"ftp_port": 70000}}, "65535"),
    ({"ps4": {"ftp_port": -1}}, "65535"),
    ({"ps4": {"ftp_port": "abc"}}, "number"),
    ({"ps4": {"firmware": "nine"}}, "firmware"),
])
def test_config_rejects_bad_values(client, base, body, needle):
    r = client.post("/api/config", base_url=base, json=body).get_json()
    assert not r["ok"] and needle in r["error"]


def test_status_survives_junk_ports(client, base):
    cfg = A.load_config()
    cfg["ps5"]["ftp_port"], cfg["ps5"]["debug_port"] = 99999, "abc"
    A.save_config(cfg)
    j = client.get("/api/status?target=ps5", base_url=base).get_json()
    assert j["ports"]["ftp_port"]["disabled"] and j["ports"]["debug_port"]["disabled"]


# ---------------------------------------------------------------- never touch payload loaders
def test_setup_test_refuses_loader_ports(client, base):
    for port in (9090, 9020, 9021):
        r = client.post("/api/setup/test", base_url=base, json={"ip": "127.0.0.1", "ftp_port": port}).get_json()
        assert not r["ok"] and "payload loader" in r["error"]


def test_setup_test_ok_when_a_payload_port_is_0(client, base):
    cfg = A.load_config(); cfg["ps5"]["payload_port"] = 0; A.save_config(cfg)
    assert client.post("/api/setup/test", base_url=base, json={"ip": "127.0.0.1", "ftp_port": 1}).get_json()["ok"]


def test_discovery_never_probes_loaders():
    assert not set(F.DISCOVER_PORTS) & F.LOADER_PORTS


# ---------------------------------------------------------------- safe data files
def test_config_never_resets_under_concurrent_saves(client, base):
    client.post("/api/config", base_url=base, json={"app": {"setup_done": True}, "ps4": {"ip": "10.9.8.7"}})
    stop, bad = [False], []

    def reader():
        while not stop[0]:
            c = A.load_config()
            if c["ps4"]["ip"] != "10.9.8.7" or not c["app"]["setup_done"]:
                bad.append(c["ps4"]["ip"])

    ts = [threading.Thread(target=reader) for _ in range(3)]
    [t.start() for t in ts]
    for i in range(150):
        client.post("/api/config", base_url=base, json={"app": {"theme": ["dark", "light"][i % 2]}})
    stop[0] = True
    [t.join() for t in ts]
    assert not bad


def test_damaged_files_are_kept_not_reset():
    A.CONFIG_PATH.write_text('{"ps4": {"ip": "10.1.1.1"', encoding="utf-8")
    A.load_config()
    assert list(A.HOME_DIR.glob("config.json.bad-*"))
    (F.DATA / "cheats.json").write_text("[{", encoding="utf-8")
    assert F.read_cheats() == [] and list(F.DATA.glob("cheats.json.bad-*"))


# ---------------------------------------------------------------- backups / restore
def test_short_read_backup_leaves_no_file(monkeypatch):
    monkeypatch.setattr(F, "_ftp_tree", lambda ftp, root: [("sdimg_a", 10)] if root.endswith("savedata/TEST00002") else [])
    monkeypatch.setattr(F, "ftp_read_all", lambda ftp, p: b"12345")
    with pytest.raises(Exception):
        F.do_backup(None, "TEST00002", "10000001")
    assert not list(F._backup_dir("TEST00002", "10000001").iterdir())


def test_listing_error_stops_backup():
    class FTP:
        def cwd(self, p):
            if p.endswith("/sub"):
                raise OSError("425 can't open data connection")
        def retrlines(self, cmd, cb):
            cb("drwxr-xr-x 1 0 0 0 Jan 1 00:00 sub")
    with pytest.raises(OSError):
        F._ftp_tree(FTP(), "/user/home/1/savedata/X")


@pytest.mark.parametrize("name,make,want", [
    ("partial.zip", lambda z: z.writestr("savedata/a", b"abc"), "incomplete"),
    ("wrong.zip", lambda z: (z.writestr("savedata/a", b"abc"),
                             z.writestr("backup.json", json.dumps({"files": [{"path": "savedata/a", "size": 9}]}))), "damaged"),
])
def test_restore_refuses_bad_backups(client, base, monkeypatch, name, make, want):
    d = F._backup_dir("TEST00001", "10000001")
    with zipfile.ZipFile(d / name, "w") as z:
        make(z)
    touched = []

    class FakeFTP:
        def __getattr__(self, n):
            touched.append(n)
            return lambda *a, **k: None
    monkeypatch.setattr(F, "open_ftp", lambda t: ({}, FakeFTP()))
    monkeypatch.setattr(F, "_usernames", lambda ftp: {})
    monkeypatch.setattr(F, "do_backup", lambda *a, **k: (_ for _ in ()).throw(ValueError("none")))
    monkeypatch.setattr(F, "_ftp_tree", lambda ftp, root: [("old", 1)])
    monkeypatch.setattr(F, "ftp_quit", lambda ftp: None)
    r = client.post("/api/saves/restore", base_url=base, json={"file": f"TEST00001/10000001/{name}"})
    assert r.status_code == 400 and want in r.get_json()["error"]
    assert not {"storbinary", "delete"} & set(touched)


@pytest.mark.parametrize("path", ["../../config.json", "..\\..\\config.json"])
def test_backup_paths_cannot_escape(client, base, path):
    assert client.get(f"/api/saves/download?file={path}", base_url=base).status_code == 404


# ---------------------------------------------------------------- payload sending
def test_payload_never_resent_after_connect():
    srv = socket.socket(); srv.bind(("127.0.0.1", 0)); srv.listen(5)
    conns = []

    def accept():
        while True:
            try:
                c, _ = srv.accept()
            except OSError:
                return
            conns.append(c); c.close()
    threading.Thread(target=accept, daemon=True).start()
    A.send_payload_blob("127.0.0.1", srv.getsockname()[1], b"x" * (8 << 20), wait=True, wait_timeout=5)
    time.sleep(0.3); srv.close()
    assert len(conns) == 1


def test_missing_payload_file_is_a_clean_error():
    r = F.send_favourite({"name": "ghost.bin", "file": "nope.bin"}, wait=False)
    assert r["ok"] is False and "missing" in r["error"]


def test_watcher_ignores_one_lost_ping_and_start(monkeypatch):
    w = F.Watcher(); fired = []
    w.fire = lambda: fired.append(1)
    seq = iter([True, True, False, True, True, False, False, False, True])
    monkeypatch.setattr(F, "ping", lambda ip: next(seq))

    class T:
        def __init__(self, target, daemon): self.t = target
        def start(self): self.t()
    monkeypatch.setattr(F.threading, "Thread", T)
    for _ in range(9):
        w.tick()
    assert len(fired) == 1


# ---------------------------------------------------------------- memory writes
class FakePS4:
    def __init__(self, name, tid): self.name, self.tid, self.writes = name, tid, []
    async def get_process_info(self, pid): return NS(name=self.name, title_id=self.tid)
    async def get_processes(self): return []
    async def get_process_maps(self, pid): return [NS(start=0x1000, end=0x2000, prot=3, name="data")]
    async def read_memory(self, pid, addr, n): return b"\0" * n
    async def write_memory(self, pid, addr, data): self.writes.append(data); return "SUCCESS"


@pytest.fixture
def fake_maps(monkeypatch):
    monkeypatch.setattr(F.C, "find_region", lambda maps, a: next((m for m in maps if m.start <= a < m.end), None))
    monkeypatch.setattr(F.C, "map_name", lambda m: m.name)
    F._pinfo_cache.clear()


def test_system_process_write_asks_first(fake_maps):
    r = asyncio.run(F._checked_write(FakePS4("SceShellUI", ""), 5, 0x1100, b"\1"))
    assert r.get("need_confirm") == "system"


@pytest.mark.parametrize("now,ok", [(("SceShellUI", ""), False), (("eboot.bin", "CUSA00001"), False),
                                    (("eboot.bin", "CUSA36309"), True), (("eboot.bin", ""), True)])
def test_undo_checks_process_identity(fake_maps, now, ok):
    F._pinfo_cache[50] = (9e18, {"name": "eboot.bin", "title_id": "CUSA36309"})   # stale cache is ignored
    ps4 = FakePS4(*now)
    r = asyncio.run(F._checked_write(ps4, 50, 0x1100, b"\0", allow_code=True, allow_system=True,
                                     expect={"name": "eboot.bin", "title_id": "CUSA36309"}))
    assert r["ok"] is ok and bool(ps4.writes) is ok


def test_pid_change_unfreezes(client, base):
    F.write_cheats([{"id": "z", "pid": 10, "addr": "0x1100", "type": "u8", "frozen": True, "value": "1", "label": "z"}])
    F.FREEZER.reload(F.read_cheats())
    r = client.post("/api/cheats/update", base_url=base, json={"id": "z", "pid": 99}).get_json()
    assert r["ok"] and not F.read_cheats()[0]["frozen"] and not F.FREEZER.items and "message" in r


def _prove_write(pid, addr, blob):
    """Record a checked write, like the page does before freezing."""
    with F._write_lock:
        F.WRITES.append({"id": "w" + addr, "t": F.datetime.now().isoformat(timespec="seconds"), "pid": pid,
                         "addr": addr, "type": "u8", "old": "00", "new": blob.hex(), "process": "eboot.bin",
                         "title_id": "", "undone": False, "host": A.tgt_cfg("ps4")["ip"]})


def test_freeze_requires_a_checked_write_first(client, base):
    F.write_cheats([{"id": "q", "pid": 7, "addr": "0x1100", "type": "u8", "frozen": False, "value": "", "label": "q"}])
    r = client.post("/api/cheats/update", base_url=base, json={"id": "q", "frozen": True, "value": "1"})
    assert r.status_code == 409 and not F.read_cheats()[0]["frozen"] and not F.FREEZER.items
    _prove_write(7, "0x1100", b"\x02")                       # a different value does not count
    r = client.post("/api/cheats/update", base_url=base, json={"id": "q", "frozen": True, "value": "1"})
    assert r.status_code == 409
    _prove_write(7, "0x1100", b"\x01")
    r = client.post("/api/cheats/update", base_url=base, json={"id": "q", "frozen": True, "value": "1"})
    assert r.get_json()["ok"] and F.read_cheats()[0]["frozen"]


def test_freezer_matches_file_under_overlapping_requests(client, base):
    for i in range(6):
        _prove_write(1, f"0x{16 * i + 16:X}", b"\x01")
    F.write_cheats([{"id": f"c{i}", "pid": 1, "addr": f"0x{16 * i + 16:X}", "type": "u8", "frozen": False,
                     "value": "1", "label": "x"} for i in range(6)])
    ts = [threading.Thread(target=lambda i=i: client.post("/api/cheats/update", base_url=base,
                                                          json={"id": f"c{i % 6}", "frozen": i % 2 == 0, "value": "1"}))
          for i in range(40)]
    [t.start() for t in ts]; [t.join() for t in ts]
    assert {x["id"] for x in F.read_cheats() if x["frozen"]} == {i[0] for i in F.FREEZER.items}


def test_freezer_stop_survives_locked_file(monkeypatch):
    F.FREEZER.items = [("c0", 1, 16, b"\1")]
    monkeypatch.setattr(F, "read_cheats", lambda: (_ for _ in ()).throw(PermissionError("locked")))
    F.FREEZER._stop_all("stopped: test")
    assert F.FREEZER.items == [] and "couldn't update" in F.FREEZER.errors["c0"]


# ---------------------------------------------------------------- misc helpers
@pytest.mark.parametrize("a,b,newer", [("1.2.0", "1.1.0", True), ("1.3.0", "1.3.0-beta", True),
                                       ("1.2.0", "1.2.0", False), ("v1.10.0", "1.9.9", True), ("", "1.0.0", False)])
def test_version_compare(a, b, newer):
    assert (F._vtuple(a) > F._vtuple(b)) is newer


@pytest.mark.parametrize("ports,banner,guess", [({2121: 1}, "220 GoldHEN FTP server v2.2", "ps4"),
                                                ({2121: 1}, "220 ftpsrv", "ps5"), ({2121: 1}, "220 FTP", ""),
                                                ({1337: 1, 744: 1}, "", "ps4")])
def test_console_guess(ports, banner, guess):
    assert F._guess(ports, banner) == guess


# ---------------------------------------------------------------- captures
@pytest.mark.parametrize("path,ok", [
    ("/user/av_contents/photo/NPXS20001/CUSA36309/01b/x.jpg", True),
    ("/user/av_contents/thumbnails/photo/../../../system/x", False),
    ("/user/home/1/savedata/x", False),
    ("/user/av_contents//x", False),
    ("/user/av_contents/photo\\..\\x", False),
])
def test_capture_paths(path, ok):
    if ok:
        assert F._safe_av_path(path) == path
    else:
        with pytest.raises(ValueError):
            F._safe_av_path(path)


def test_capture_time():
    assert F._media_time("20261129_030654_00727665.jpg") == "2026-11-29 03:06:54"
    assert F._media_time("odd.jpg") == ""


def test_inline_only_for_media(client, base, monkeypatch):
    class FTP:
        def voidcmd(self, c): pass
        def size(self, p): return 3
        def transfercmd(self, c, rest=None): return NS(recv=lambda n, d=[b"abc"]: d.pop() if d else b"", close=lambda: None)
        def voidresp(self): pass
        def quit(self): pass
        def close(self): pass
    monkeypatch.setattr(A, "ftp_connect", lambda c: FTP())
    r = client.get("/api/ftp/download?target=ps4&inline=1&path=/x/page.html", base_url=base)
    assert r.headers["Content-Disposition"].startswith("attachment") and r.mimetype == "application/octet-stream"
    r = client.get("/api/ftp/download?target=ps4&inline=1&path=/x/shot.jpg", base_url=base)
    assert r.headers["Content-Disposition"].startswith("inline") and r.mimetype == "image/jpeg"
    assert "sandbox" in r.headers["Content-Security-Policy"]


# ---------------------------------------------------------------- automatic save backups
def test_autobackup_trim_keeps_newest_and_manual():
    d = F._backup_dir("TEST00003", "10000001")
    for name in ("TEST00003_20260101-000001-aaaa_sched.zip", "TEST00003_20260101-000002-bbbb_sched.zip",
                 "TEST00003_20260101-000003-cccc_sched.zip", "TEST00003_20260101-000000-dddd.zip",
                 "TEST00003_20260101-000000-eeee_auto.zip"):
        (d / name).write_bytes(b"x")
    assert F.AutoBackup._trim("TEST00003", "10000001", 2) == 1
    left = sorted(p.name for p in d.iterdir())
    assert "TEST00003_20260101-000001-aaaa_sched.zip" not in left                       # oldest scheduled gone
    assert "TEST00003_20260101-000000-dddd.zip" in left and "TEST00003_20260101-000000-eeee_auto.zip" in left


def test_autobackup_settings_validation(client, base):
    assert not client.post("/api/autobackup", base_url=base, json={"games": ["../x"]}).get_json()["ok"]
    assert not client.post("/api/autobackup", base_url=base, json={"games": [], "keep": 0}).get_json()["ok"]
    r = client.post("/api/autobackup", base_url=base, json={"games": ["CUSA00001", "CUSA00001"], "keep": 3}).get_json()
    assert r["ok"] and r["games"] == ["CUSA00001"] and r["keep"] == 3
    client.post("/api/autobackup", base_url=base, json={"games": []})


def test_console_start_runs_autobackup(monkeypatch):
    ran = []
    monkeypatch.setattr(F.AUTOBACKUP, "games", lambda: ["CUSA00001"])
    monkeypatch.setattr(F.AUTOBACKUP, "run", lambda reason="manual": ran.append(reason))
    monkeypatch.setattr(F.Watcher, "BOOT_DELAY", 0)
    w = F.Watcher()
    monkeypatch.setattr(w, "enabled", lambda: False)                  # auto-send off: only backups
    w.fire()
    assert ran == ["console started"] and w.active()


# ---------------------------------------------------------------- pointer scan
def test_pointer_search_and_resolve():
    import numpy as np
    import pointers as P
    # eboot.bin at 0x1000; heap A at 0x100000; heap B at 0x200000
    # [eboot+0x10] = 0x100100 ; [0x100110] = 0x200000 ; target = 0x200040
    mem = {0x1010: 0x100100, 0x100110: 0x200000, 0x100500: 0x200030, 0x300000: 0x200040}
    addrs = np.array(list(mem), dtype=np.uint64); vals = np.array(list(mem.values()), dtype=np.uint64)
    o = np.argsort(vals); addrs, vals = addrs[o], vals[o]
    ranges = [(0x1000, 0x2000, "eboot.bin")]
    res = P.find_paths(addrs, vals, ranges, {"eboot.bin": 0x1000}, 0x200040, max_depth=3, max_offset=0x100)
    assert {"module": "eboot.bin", "offset": 0x10, "offsets": [0x10, 0x40]} in res
    # no path from a heap-only pointer chain (0x300000 isn't in a module)
    assert all(r["module"] == "eboot.bin" for r in res)

    class Fake:
        async def get_process_maps(self, pid):
            return [NS(start=0x1000, end=0x2000, prot=3, name="eboot.bin")]
        async def read_memory(self, pid, a, n):
            return mem.get(a, 0).to_bytes(8, "little")
    monkey_name = F.C.map_name
    F.C.map_name = lambda m: m.name
    try:
        assert asyncio.run(P.resolve(Fake(), 1, {"module": "eboot.bin", "offset": 0x10, "offsets": [0x10, 0x40]})) == 0x200040
        assert asyncio.run(P.resolve(Fake(), 1, {"module": "libc.prx", "offset": 0, "offsets": [0]})) is None
    finally:
        F.C.map_name = monkey_name


GOLDHEN_JSON = json.dumps({"name": "Test Game", "id": "CUSA00002", "version": "01.00", "process": "eboot.bin",
    "mods": [{"name": "Godmode", "type": "checkbox", "memory": [{"offset": "668DA3", "on": "90909090", "off": "C5FA1100"}]},
             {"name": "Broken", "type": "checkbox", "memory": [{"offset": "10", "on": "9090", "off": "C5"}]}],
    "credits": ["someone"]})
SHN = """<Trainer Game="Test Game" Moder="someone" Cusa="CUSA00002" Version="01.00" Process="eboot.bin">
  <Cheat Text="Inf ammo"><Cheatline><Offset>1A2B</Offset><Section>0</Section>
    <ValueOn>90-90</ValueOn><ValueOff>C5-FA</ValueOff></Cheatline></Cheat>
  <Cheat Text="Other module"><Cheatline><Offset>10</Offset><Section>3</Section>
    <ValueOn>90</ValueOn><ValueOff>C5</ValueOff></Cheatline></Cheat>
</Trainer>"""
CHT = "1.5|eboot.bin|ID:CUSA99999|VER:09.99|FM:672\n" \
      "data|2|ABCDE|4 bytes|999|0|Gold|30ABCDE\n" \
      "simple pointer|pointer|@1_2_3+4|data|4 bytes|1|0|ptr|\n"


def test_cheat_file_parsers():
    import cheatfiles as CF
    d = CF.parse_goldhen_json(GOLDHEN_JSON)
    assert d["title_id"] == "CUSA00002" and len(d["mods"]) == 1 and d["skipped"] == 1     # on/off length mismatch skipped
    assert d["mods"][0]["patches"] == [{"offset": 0x668DA3, "on": "90909090", "off": "C5FA1100"}]
    s = CF.parse_shn(SHN)
    assert [m["name"] for m in s["mods"]] == ["Inf ammo"] and s["skipped"] == 1           # non-main section skipped
    assert s["mods"][0]["patches"][0] == {"offset": 0x1A2B, "on": "9090", "off": "C5FA"}
    meta, entries, skipped = CF.parse_cht(CHT)
    assert meta["title_id"] == "CUSA99999" and skipped == 1
    assert entries == [{"label": "Gold", "addr": "0x30ABCDE", "type": "u32", "value": "999"}]
    for bad in ('{"mods": "x"}', "[]"):
        with pytest.raises(ValueError):
            CF.parse_goldhen_json(bad)


def test_cheat_file_import_and_wrong_game(client, base, monkeypatch, fake_maps):
    import io
    import cheatfiles as CF
    import pointers as P
    r = client.post("/api/cheatfiles/import", base_url=base,
                    data={"file": (io.BytesIO(GOLDHEN_JSON.encode()), "CUSA00002_01.00.json")}).get_json()
    assert r["ok"] and r["mods"] == 1
    fid = r["id"]
    assert client.get("/api/cheatfiles", base_url=base).get_json()["files"][0]["id"] == fid

    class Game(FakePS4):
        async def get_process_maps(self, pid):
            return [NS(start=0x400000, end=0x1400000, prot=5, name="eboot.bin")]
        async def read_memory(self, pid, addr, n):                    # read-back sees the last write
            return self.writes[-1][:n] if self.writes else b"\0" * n
    ps4 = Game("eboot.bin", "CUSA11111")                                     # a different game is running
    monkeypatch.setattr(P, "_new_ps4", lambda: ps4)
    r = client.post("/api/cheatfiles/apply", base_url=base, json={"id": fid, "mod": 0, "on": True, "pid": 5})
    assert r.status_code == 409 and r.get_json()["need_confirm"] == "title" and not ps4.writes
    ps4.tid = "CUSA00002"                                                     # right game: patch is code -> asks
    r = client.post("/api/cheatfiles/apply", base_url=base, json={"id": fid, "mod": 0, "on": True, "pid": 5})
    assert r.status_code == 409 and r.get_json()["need_confirm"] == "code" and not ps4.writes
    F._pinfo_cache.clear()
    n_writes = len(F.WRITES)
    r = client.post("/api/cheatfiles/apply", base_url=base,
                    json={"id": fid, "mod": 0, "on": True, "pid": 5, "allow_code": True})
    assert r.get_json()["ok"] and ps4.writes == [bytes.fromhex("90909090")]
    assert len(F.WRITES) == n_writes + 1 and F.WRITES[-1]["addr"] == f"0x{0x400000 + 0x668DA3:X}"
    client.post("/api/cheatfiles/delete", base_url=base, json={"id": fid})


def test_rpi_lenient_json():
    import remoteinstall as R
    d = R.rpi_json('{ "status": "success", "task_id": 0x1F, "length": 0x100, "neg": -0x2, "title": "A 0x10 B" }')
    assert d == {"status": "success", "task_id": 31, "length": 256, "neg": -2, "title": "A 0x10 B"}


def test_remote_install_end_to_end(client, base, monkeypatch, tmp_path):
    """A stand-in for Remote Package Installer: it answers like RPI (hex numbers)
    and downloads the package from the dashboard's file server in byte ranges."""
    import http.server
    import urllib.request as UR
    import remoteinstall as R
    pkg = tmp_path / "Test Game.pkg"
    payload = b"\x7fCNT" + bytes(range(256)) * 4096
    pkg.write_bytes(payload)
    got = {}

    class FakeRPI(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a): pass
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if self.path == "/api/install":
                url = body["packages"][0]
                head = UR.urlopen(UR.Request(url, headers={"Range": "bytes=0-99"}))
                assert head.status == 206 and head.headers["Content-Range"] == f"bytes 0-99/{len(payload)}"
                part1 = head.read()
                part2 = UR.urlopen(UR.Request(url, headers={"Range": "bytes=100-"})).read()
                got["data"] = part1 + part2
                got["url"] = url
                out = '{ "status": "success", "task_id": 0x7, "title": "Test Game" }'
            else:
                n = len(got.get("data", b""))
                out = f'{{ "status": "success", "error": 0x0, "length_total": 0x{len(payload):X}, "transferred_total": 0x{n:X} }}'
            self.send_response(200); self.send_header("Content-Length", str(len(out))); self.end_headers()
            self.wfile.write(out.encode())

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), FakeRPI)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    monkeypatch.setattr(R, "RPI_PORT", srv.server_address[1])
    client.post("/api/config", base_url=base, json={"ps4": {"ip": "127.0.0.1"}})
    try:
        assert client.get("/api/rpi/status", base_url=base).get_json()["available"]
        r = client.post("/api/rpi/install", base_url=base, json={"path": str(pkg)}).get_json()
        assert r["ok"] and R.TASKS[r["task_id"]]["tid"] == 7 and R.TASKS[r["task_id"]]["host"] == "127.0.0.1"
        assert got["data"] == payload                                   # the console got the exact file
        token_url = got["url"]
        p = client.get(f"/api/rpi/progress?task_id={r['task_id']}", base_url=base).get_json()
        assert p["finished"] and p["total"] == len(payload)
        with pytest.raises(Exception):                                  # share removed once finished
            UR.urlopen(token_url, timeout=3)
        bad = client.post("/api/rpi/install", base_url=base, json={"path": str(tmp_path / "x.txt")}).get_json()
        assert not bad["ok"]
    finally:
        srv.shutdown()
        R._stop_server()


# ---------------------------------------------------------------- phone access
@pytest.fixture
def lan(monkeypatch):
    monkeypatch.setattr(A.ACCESS, "ips", lambda: ["192.168.1.53"])
    monkeypatch.setattr(A.ACCESS, "bound_lan", True)
    A.ACCESS.code = None
    (F.DATA / "sessions.json").unlink(missing_ok=True)
    pc = A.app.test_client()
    phone = A.app.test_client()
    phone.environ_base["REMOTE_ADDR"] = "192.168.1.70"
    yield pc, phone, "http://192.168.1.53:8777"
    (F.DATA / "sessions.json").unlink(missing_ok=True)


def test_phone_blocked_when_access_off(client, base):
    phone = A.app.test_client(); phone.environ_base["REMOTE_ADDR"] = "192.168.1.70"
    assert phone.get("/api/config", base_url=base).status_code == 403


def test_phone_must_pair(lan, base):
    pc, phone, url = lan
    assert phone.get("/", base_url=url).status_code == 302                         # -> /pair
    assert phone.get("/pair", base_url=url).status_code == 200
    assert phone.get("/api/config", base_url=url).status_code == 401
    assert phone.post("/api/access/code", base_url=url).status_code == 403          # can't manage from a phone
    assert phone.get("/api/config", base_url="http://evil.example:8777").status_code == 403
    outsider = A.app.test_client(); outsider.environ_base["REMOTE_ADDR"] = "8.8.8.8"
    assert outsider.get("/pair", base_url=url).status_code == 403                   # public address


def test_pairing_flow_and_removal(lan, base):
    pc, phone, url = lan
    code = pc.post("/api/access/code", base_url=base).get_json()["code"]
    wrong = "000000" if code != "000000" else "111111"
    r = phone.post("/api/pair", base_url=url, json={"code": wrong})
    assert r.status_code == 403 and "4 tries left" in r.get_json()["error"]
    r = phone.post("/api/pair", base_url=url, json={"code": code, "name": "test phone"})
    assert r.get_json()["ok"] and "HttpOnly" in r.headers["Set-Cookie"] and "SameSite=Strict" in r.headers["Set-Cookie"]
    assert phone.get("/api/config", base_url=url).status_code == 200                # paired
    assert phone.post("/api/pair", base_url=url, json={"code": code}).status_code == 403   # one code, one device
    devs = pc.get("/api/access", base_url=base).get_json()["devices"]
    assert [d["name"] for d in devs] == ["test phone"]
    pc.post("/api/access/remove", base_url=base, json={"id": devs[0]["id"]})
    assert phone.get("/api/config", base_url=url).status_code == 401                # removed


def test_pairing_code_locks_after_5_tries(lan, base):
    pc, phone, url = lan
    code = pc.post("/api/access/code", base_url=base).get_json()["code"]
    wrong = "000000" if code != "000000" else "111111"
    for _ in range(5):
        phone.post("/api/pair", base_url=url, json={"code": wrong})
    assert phone.post("/api/pair", base_url=url, json={"code": code}).status_code == 403
    assert pc.get("/api/access", base_url=base).get_json()["code"] is None


def test_phone_cross_origin_post_blocked(lan, base):
    pc, phone, url = lan
    code = pc.post("/api/access/code", base_url=base).get_json()["code"]
    phone.post("/api/pair", base_url=url, json={"code": code})
    r = phone.post("/api/config", base_url=url, json={}, headers={"Origin": "http://evil.example"})
    assert r.status_code == 403


# ---------------------------------------------------------------- v1.3.0 review fixes
def test_download_byte_ranges(client, base, monkeypatch):
    data = bytes(range(256)) * 4
    class FTP:
        def voidcmd(self, c): pass
        def size(self, p): return len(data)
        def transfercmd(self, c, rest=None):
            buf = [data[rest or 0:]]
            return NS(recv=lambda n: (lambda b: (buf.__setitem__(0, b[n:]), b[:n])[1])(buf[0]), close=lambda: None)
        def voidresp(self): pass
        def quit(self): pass
        def close(self): pass
    monkeypatch.setattr(A, "ftp_connect", lambda c: FTP())
    r = client.get("/api/ftp/download?target=ps4&path=/x/clip.mp4", base_url=base, headers={"Range": "bytes=100-199"})
    assert r.status_code == 206 and r.data == data[100:200] and r.headers["Content-Range"] == f"bytes 100-199/{len(data)}"
    r = client.get("/api/ftp/download?target=ps4&path=/x/clip.mp4", base_url=base, headers={"Range": "bytes=1000-"})
    assert r.status_code == 206 and r.data == data[1000:]
    r = client.get("/api/ftp/download?target=ps4&path=/x/clip.mp4", base_url=base, headers={"Range": "bytes=5000-"})
    assert r.status_code == 416
    r = client.get("/api/ftp/download?target=ps4&path=/x/clip.mp4", base_url=base)
    assert r.status_code == 200 and r.data == data and r.headers["Accept-Ranges"] == "bytes"


def test_save_restore_and_backup_dont_overlap(client, base):
    F.SAVE_LOCK.acquire()
    try:
        r = client.post("/api/saves/backup", base_url=base, json={"id": "CUSA00001", "uid": "10000001"})
        assert r.status_code == 409 and "another save" in r.get_json()["error"]
    finally:
        F.SAVE_LOCK.release()


def test_cheat_apply_asks_when_game_unknown(client, base, monkeypatch, fake_maps):
    import io
    import pointers as P
    fid = client.post("/api/cheatfiles/import", base_url=base,
                      data={"file": (io.BytesIO(GOLDHEN_JSON.encode()), "c.json")}).get_json()["id"]
    ps4 = FakePS4("eboot.bin", "")                                     # title ID couldn't be read
    monkeypatch.setattr(P, "_new_ps4", lambda: ps4)
    r = client.post("/api/cheatfiles/apply", base_url=base, json={"id": fid, "mod": 0, "on": True, "pid": 5})
    assert r.status_code == 409 and r.get_json()["need_confirm"] == "title" and not ps4.writes
    client.post("/api/cheatfiles/delete", base_url=base, json={"id": fid})


def test_missing_thumbnail_is_remembered(client, base, monkeypatch):
    calls = []
    def no_thumb(target):
        calls.append(1)
        class FTP: pass
        return {}, FTP()
    monkeypatch.setattr(F, "open_ftp", no_thumb)
    monkeypatch.setattr(F, "ftp_read_all", lambda ftp, p: (_ for _ in ()).throw(F.ftplib.error_perm("550 no")))
    monkeypatch.setattr(F, "ftp_quit", lambda ftp: None)
    path = "/user/av_contents/thumbnails/video/NPXS20001/CUSA00001/abc/x.mp4.jpg"
    for _ in range(3):
        assert client.get(f"/api/media/thumb?path={path}", base_url=base).status_code == 404
    assert len(calls) == 1


def test_rpi_progress_retries_then_finishes(client, base, monkeypatch):
    import remoteinstall as R
    R.TASKS[42] = {"name": "x.pkg", "token": "t", "started": 0, "last": {"total": 100, "done": 50}}
    monkeypatch.setattr(R, "rpi_call", lambda *a, **k: (_ for _ in ()).throw(OSError("timed out")))
    client.post("/api/config", base_url=base, json={"ps4": {"ip": "127.0.0.1"}})
    r = client.get("/api/rpi/progress?task_id=42", base_url=base).get_json()
    assert not r["ok"] and r["retry"]                                    # one slow reply: keep polling
    R.TASKS[42]["last"] = {"total": 100, "done": 100}                     # everything was transferred
    r = client.get("/api/rpi/progress?task_id=42", base_url=base).get_json()
    assert r["ok"] and r["finished"]


def test_pointer_chain_parsing():
    import pointers as P
    assert P.parse_chain({"module": "eboot.bin", "offset": "0x10", "offsets": ["0x8", 16]}) == \
        {"module": "eboot.bin", "offset": 16, "offsets": [8, 16]}
    for bad in ({}, {"module": "x", "offset": 0, "offsets": []}, {"module": "x", "offset": -1, "offsets": [1]}):
        with pytest.raises(ValueError):
            P.parse_chain(bad)


# ---------------------------------------------------------------- stop when the page is closed
@pytest.fixture
def life(monkeypatch):
    import lifetime as L
    L._reset()
    exits = []
    stop = threading.Event()
    monkeypatch.setattr(L.os, "_exit", lambda code: exits.append(code) or stop.set())   # end the loop cleanly
    monkeypatch.setattr(L, "GRACE", 0.3)
    flags = {"keep": False, "busy": False}
    t = L.watch(lambda: flags["keep"], lambda: flags["busy"], lambda: None, poll=0.05, stop=stop)
    yield L, exits, flags
    stop.set(); t.join(1)
    L._reset()


def test_no_exit_before_any_page(life):
    L, exits, flags = life
    time.sleep(0.6)
    assert not exits


def test_exit_after_last_page_closes(life):
    L, exits, flags = life
    L.heartbeat("a"); L.bye("a")
    time.sleep(0.8)
    assert exits == [0]


def test_reload_does_not_exit(life):
    L, exits, flags = life
    L.heartbeat("a"); L.bye("a"); time.sleep(0.1); L.heartbeat("b")     # page reloaded
    time.sleep(0.6)
    assert not exits


def test_waits_for_busy_job_and_streams(life):
    L, exits, flags = life
    flags["busy"] = True
    L.request_started()                         # e.g. an upload still streaming
    L.heartbeat("a"); L.bye("a")
    time.sleep(0.6)
    assert not exits
    L.request_finished(); time.sleep(0.4)
    assert not exits                            # the background job is still running
    flags["busy"] = False; time.sleep(0.5)
    assert exits == [0]


def test_keep_running_setting(life):
    L, exits, flags = life
    flags["keep"] = True
    L.heartbeat("a"); L.bye("a")
    time.sleep(0.6)
    assert not exits


def test_heartbeat_endpoints(client, base):
    import lifetime as L
    L._reset()
    client.post("/api/heartbeat", base_url=base, json={"page": "p1"})
    assert L.open_pages() == 1
    client.post("/api/bye", base_url=base, data=json.dumps({"page": "p1"}), content_type="application/json")
    assert L.open_pages() == 0
    L._reset()


# ---------------------------------------------------------------- review round 2 fixes
def test_empty_file_download(client, base, monkeypatch):
    class FTP:
        def voidcmd(self, c): pass
        def size(self, p): return 0
        def transfercmd(self, c, rest=None): return NS(recv=lambda n: b"", close=lambda: None)
        def voidresp(self): pass
        def quit(self): pass
        def close(self): pass
    monkeypatch.setattr(A, "ftp_connect", lambda c: FTP())
    r = client.get("/api/ftp/download?target=ps4&path=/x/empty.log", base_url=base)
    assert r.status_code == 200 and r.data == b"" and r.headers["Content-Length"] == "0"


def test_cheat_never_half_applied(client, base, monkeypatch, fake_maps):
    import io
    import pointers as P
    doc = json.dumps({"name": "T", "id": "CUSA00002", "version": "01.00", "process": "eboot.bin",
                      "mods": [{"name": "two", "type": "checkbox", "memory": [
                          {"offset": "10", "on": "01", "off": "00"},            # data: fine
                          {"offset": "900000", "on": "90", "off": "C5"}]}]})   # outside the module: unmapped
    fid = client.post("/api/cheatfiles/import", base_url=base, data={"file": (io.BytesIO(doc.encode()), "t.json")}).get_json()["id"]

    class Game(FakePS4):
        async def get_process_maps(self, pid):
            return [NS(start=0x400000, end=0x500000, prot=3, name="eboot.bin")]
    ps4 = Game("eboot.bin", "CUSA00002")
    monkeypatch.setattr(P, "_new_ps4", lambda: ps4)
    r = client.post("/api/cheatfiles/apply", base_url=base, json={"id": fid, "mod": 0, "on": True, "pid": 5})
    assert not r.get_json()["ok"] and not ps4.writes                         # nothing written at all
    client.post("/api/cheatfiles/delete", base_url=base, json={"id": fid})


def test_rpi_unknown_task_stops_polling(client, base):
    import remoteinstall as R
    R.TASKS.pop(999, None)
    client.post("/api/config", base_url=base, json={"ps4": {"ip": "127.0.0.1"}})
    r = client.get("/api/rpi/progress?task_id=999", base_url=base)
    assert r.status_code == 404 and not r.get_json().get("retry")


def test_hidden_page_survives_silence(monkeypatch):
    import lifetime as L
    L._reset()
    L.heartbeat("phone", hidden=True)
    L.heartbeat("pc")
    now = time.time()
    monkeypatch.setattr(L.time, "time", lambda: now + 200)          # 200 s of silence
    assert L.open_pages() == 1                                      # the visible page is gone, the hidden one stays
    monkeypatch.setattr(L.time, "time", lambda: now + 4000)
    assert L.open_pages() == 0
    L._reset()


def test_background_busy_rules(monkeypatch):
    import remoteinstall as R
    R.SHARES.clear()
    assert not A._background_busy()
    R.SHARES["t"] = {"path": "x", "name": "x.pkg", "size": 1, "last": time.time(), "sent": 0}
    assert A._background_busy()                                     # the console is fetching it
    R.SHARES["t"]["last"] = time.time() - 600
    assert not A._background_busy()                                 # nobody fetched it for 10 min
    R.SHARES.clear()
    F.FREEZER.items = [("c", 1, 16, b"\1")]
    assert A._background_busy()                                     # frozen values need the dashboard
    F.FREEZER.items = []


def test_late_hidden_beacon_does_not_revive_closed_page():
    import lifetime as L
    L._reset()
    L.heartbeat("p"); L.bye("p"); L.heartbeat("p", hidden=True)     # beacons arrived out of order
    assert L.open_pages() == 0
    L.heartbeat("p")                                                 # a late ordinary heartbeat: ignored
    assert L.open_pages() == 0
    L.heartbeat("p", revive=True)                                    # back/forward cache: open again
    assert L.open_pages() == 1
    L._reset()


def test_background_tab_stays_open_while_heartbeating(monkeypatch):
    import lifetime as L
    L._reset()
    now = time.time()
    for minute in range(0, 120, 1):                                  # 2 h in the background, 1 beat/min
        monkeypatch.setattr(L.time, "time", lambda m=minute: now + m * 60)
        L.heartbeat("tab", hidden=True)
        assert L.open_pages() == 1
    L._reset()


def test_request_counting_normal_and_streams(client, base):
    import lifetime as L
    L._reset()
    client.get("/api/config", base_url=base)
    client.get("/static/extras.js", base_url=base)
    assert L._state["inflight"] == 0                                   # plain and file responses
    r = client.get("/api/ftp/search?target=ps4&path=/&q=", base_url=base)   # error JSON, not a stream
    assert L._state["inflight"] == 0
    stream = A._counted_stream(iter([b"a", b"b"]), "rid1")
    L.request_started("rid1", "/x")
    next(stream)
    del stream                                                          # dropped mid-stream (connection lost)
    import gc; gc.collect()
    assert L._state["inflight"] == 0
    L._reset()


# ---------------------------------------------------------------- file manager
class FakeFTPStore:
    """Tiny in-memory FTP server stand-in for the file manager endpoints."""
    def __init__(self, files=None):
        self.files, self.dirs, self.renamed = dict(files or {}), set(), []
    def storbinary(self, cmd, f): self.files[cmd[5:]] = f.read()
    def mkd(self, p):
        if p in self.dirs: raise F.ftplib.error_perm("550 exists")
        self.dirs.add(p)
    def size(self, p): return len(self.files[p])
    def retrbinary(self, cmd, cb): cb(self.files[cmd[5:]])
    def rename(self, a, b): self.renamed.append((a, b))
    def quit(self): pass
    def close(self): pass


def test_folder_upload_and_bad_names(client, base, monkeypatch):
    import io
    ftp = FakeFTPStore()
    monkeypatch.setattr(A, "ftp_connect", lambda c: ftp)
    r = client.post("/api/ftp/upload", base_url=base, data={"target": "ps4", "path": "/data", "relpath": "a/b/c.txt",
                                                           "file": (io.BytesIO(b"hi"), "c.txt")}).get_json()
    assert r["ok"] and ftp.files["/data/a/b/c.txt"] == b"hi" and {"/data/a", "/data/a/b"} <= ftp.dirs
    for bad in ("../x.txt", "a/../../x", "/abs.txt", "a//b"):
        r = client.post("/api/ftp/upload", base_url=base, data={"target": "ps4", "path": "/data", "relpath": bad,
                                                               "file": (io.BytesIO(b"x"), "x")}).get_json()
        assert not r["ok"] or bad == "/abs.txt"           # a leading / is just stripped


def test_text_view_edit_and_binary(client, base, monkeypatch):
    ftp = FakeFTPStore({"/data/a.ini": b"key=1\n", "/data/b.bin": b"\x00\x01"})
    monkeypatch.setattr(A, "ftp_connect", lambda c: ftp)
    assert client.get("/api/ftp/text?target=ps4&path=/data/a.ini", base_url=base).get_json()["text"] == "key=1\n"
    assert "binary" in client.get("/api/ftp/text?target=ps4&path=/data/b.bin", base_url=base).get_json()["error"]
    assert client.post("/api/ftp/text", base_url=base, json={"path": "/data/a.ini", "text": "key=2\n"}).get_json()["ok"]
    assert ftp.files["/data/a.ini"] == b"key=2\n"


def test_rename_needs_full_path(client, base, monkeypatch):
    ftp = FakeFTPStore()
    monkeypatch.setattr(A, "ftp_connect", lambda c: ftp)
    assert not client.post("/api/ftp/op", base_url=base, json={"op": "rename", "path": "/data/a", "to": "b"}).get_json()["ok"]
    assert client.post("/api/ftp/op", base_url=base, json={"op": "rename", "path": "/data/a", "to": "/data/b"}).get_json()["ok"]
    assert ftp.renamed == [("/data/a", "/data/b")]


# ---------------------------------------------------------------- notifications
def test_notification_text_never_in_the_command(monkeypatch):
    import notify as N
    seen = {}
    def fake_run(args, env=None, **k):
        seen["args"], seen["env"] = args, env
        return NS(returncode=0, stdout="", stderr="")
    monkeypatch.setattr(N.subprocess, "run", fake_run)
    monkeypatch.setattr(N.os, "name", "nt")
    evil = "x'; Remove-Item C:\\ -Recurse; '"
    N.send(evil, evil, wait=True)
    assert evil not in " ".join(seen["args"]) and seen["env"]["PSHD_TITLE"] == evil


def test_notifications_respect_setting(client, base, monkeypatch):
    import notify as N
    sent = []
    monkeypatch.setattr(N, "send", lambda t, x, wait=False: sent.append(t))
    client.post("/api/config", base_url=base, json={"app": {"notifications": False}})
    F.notify_user("a", "b")
    client.post("/api/config", base_url=base, json={"app": {"notifications": True}})
    F.notify_user("c", "d")
    assert sent == ["c"]


# ---------------------------------------------------------------- saved consoles
def test_saved_consoles_switch(client, base):
    (F.DATA / "profiles.json").unlink(missing_ok=True)
    client.post("/api/config", base_url=base, json={"ps4": {"ip": "10.0.0.1"}})
    client.post("/api/profiles/save", base_url=base, json={"target": "ps4", "name": "Living room"})
    client.post("/api/config", base_url=base, json={"ps4": {"ip": "10.0.0.2"}})
    r = client.post("/api/profiles/save", base_url=base, json={"target": "ps4", "name": "Bedroom"}).get_json()
    assert [(p["name"], p["active"]) for p in r["profiles"]] == [("Living room", False), ("Bedroom", True)]
    lr = r["profiles"][0]["id"]
    assert client.post("/api/profiles/use", base_url=base, json={"id": lr}).get_json()["config"]["ps4"]["ip"] == "10.0.0.1"
    r = client.post("/api/profiles/save", base_url=base, json={"target": "ps4", "name": "living ROOM"}).get_json()
    assert len(r["profiles"]) == 2                                   # same name (any case) updates, no duplicate
    assert not client.post("/api/profiles/save", base_url=base, json={"target": "ps4", "name": ""}).get_json()["ok"]
    (F.DATA / "profiles.json").unlink(missing_ok=True)


# ---------------------------------------------------------------- GoldHEN plugins + klog
def test_plugins_ini_editing_keeps_the_rest():
    import goldhen as G
    ini = "; my notes\n[CUSA36309]\n/data/GoldHEN/plugins/afr.prx\n\n[CUSA00001]\n;/data/GoldHEN/plugins/x.prx\n"
    a = G.set_plugin(ini, "default", "/data/GoldHEN/plugins/game_patch.prx", True)
    b = G.set_plugin(a, "CUSA36309", "/data/GoldHEN/plugins/afr.prx", False)
    c = G.set_plugin(b, "CUSA00001", "/data/GoldHEN/plugins/x.prx", True)
    s, order = G.parse_ini(c)
    assert c.startswith("; my notes\n") and order == ["CUSA36309", "CUSA00001", "default"]
    assert s == {"CUSA36309": {"/data/GoldHEN/plugins/afr.prx": False},
                 "CUSA00001": {"/data/GoldHEN/plugins/x.prx": True},
                 "default": {"/data/GoldHEN/plugins/game_patch.prx": True}}
    assert G.set_plugin(c, "CUSA36309", "/data/GoldHEN/plugins/afr.prx", False) == c       # idempotent


def test_plugin_names_and_upload_checks(client, base, monkeypatch):
    import io
    import goldhen as G
    for bad in ("../x.prx", "a/b.prx", "x.bin", "x .prx"):
        r = client.post("/api/plugins/set", base_url=base, json={"section": "default", "plugin": bad, "enabled": True})
        assert not r.get_json()["ok"]
    stored = {}
    class FTP:
        def mkd(self, p): raise F.ftplib.error_perm("550")
        def storbinary(self, cmd, f): stored[cmd] = f.read()
    monkeypatch.setattr(F, "open_ftp", lambda t: ({}, FTP()))
    monkeypatch.setattr(F, "ftp_quit", lambda ftp: None)
    r = client.post("/api/plugins/upload", base_url=base, data={"file": (io.BytesIO(b"MZ not elf"), "x.prx")}).get_json()
    assert not r["ok"] and not stored
    r = client.post("/api/plugins/upload", base_url=base, data={"file": (io.BytesIO(b"\x7fELF...."), "ok.prx")}).get_json()
    assert r["ok"] and "STOR /data/GoldHEN/plugins/ok.prx" in stored


def test_klog_stream_lines(client, base, monkeypatch):
    import goldhen as G
    chunks = [b"line one\nline ", b"two\n", b""]
    class Sock:
        def settimeout(self, t): pass
        def recv(self, n): return chunks.pop(0)
        def close(self): pass
    monkeypatch.setattr(G.socket, "create_connection", lambda *a, **k: Sock())
    r = client.get("/api/klog?target=ps4", base_url=base)
    msgs = [json.loads(l) for l in r.data.decode().splitlines() if l.strip()]
    assert [m["line"] for m in msgs if "line" in m] == ["line one", "line two"]
    assert any("closed" in m for m in msgs)


# ---------------------------------------------------------------- game manager
def test_update_lookup_parsing():
    import gamemanager as G
    assert G.update_url("cusa00002").startswith("http://gs-sec.ww.np.dl.playstation.net/plo/np/CUSA00002/")
    xml = ("<?xml version='1.0'?><titlepatch titleid='CUSA00960'><tag name='5'><package version='01.36' "
           "size='89915392' system_ver='0x06710000'><paramsfo><title>PS Vue</title></paramsfo></package></tag></titlepatch>")
    assert G.parse_update_xml(xml) == {"version": "01.36", "size": 89915392, "fw": "6.71", "title": "PS Vue"}
    assert G.fw_from_system_ver("0x09008000") == "9.00" and G.fw_from_system_ver("0") == ""


def test_update_check_compares_versions(client, base, monkeypatch):
    import gamemanager as G
    monkeypatch.setattr(G, "check_one", lambda tid, timeout=10: {"CUSA00001": {"version": "01.05", "size": 1, "fw": "12.00"},
                                                                 "CUSA00002": {"none": True}}[tid])
    client.post("/api/config", base_url=base, json={"ps4": {"firmware": "11.00"}})
    r = client.post("/api/games/updates", base_url=base, json={"games": [
        {"id": "CUSA00001", "version": "01.00"}, {"id": "CUSA00002", "version": "01.00"}, {"id": "APOL00004", "version": "1"}]}).get_json()
    assert r["results"]["CUSA00001"]["newer"] and r["results"]["CUSA00001"]["needs_fw"]
    assert r["results"]["CUSA00002"] == {"latest": "", "newer": False} and "APOL00004" not in r["results"]


def test_uninstall_through_rpi(client, base, monkeypatch):
    import gamemanager as G
    calls = []
    monkeypatch.setattr(A, "probe_port", lambda ip, port, *a, **k: True)
    monkeypatch.setattr(F.C, "probe_port", lambda ip, port, *a, **k: True)
    monkeypatch.setattr(G.R, "rpi_call", lambda ip, path, body, timeout=10: calls.append((path, body)) or {"status": "success"})
    assert client.post("/api/games/uninstall", base_url=base, json={"id": "CUSA00001", "what": "patch"}).get_json()["ok"]
    assert calls == [("/api/uninstall_patch", {"title_id": "CUSA00001"})]
    assert not client.post("/api/games/uninstall", base_url=base, json={"id": "../x", "what": "game"}).get_json()["ok"]
    monkeypatch.setattr(F.C, "probe_port", lambda ip, port, *a, **k: False)
    r = client.post("/api/games/uninstall", base_url=base, json={"id": "CUSA00001", "what": "game"}).get_json()
    assert not r["ok"] and "Remote Package Installer" in r["error"]


# ---------------------------------------------------------------- homebrew store
def _fake_catalog(path):
    import sqlite3
    con = sqlite3.connect(path)
    con.execute('CREATE TABLE homebrews (id TEXT, name TEXT, Author TEXT, "desc" TEXT, image TEXT, package TEXT, version TEXT, Size TEXT, apptype TEXT)')
    con.executemany("INSERT INTO homebrews VALUES (?,?,?,?,?,?,?,?,?)", [
        ("APOL00004", "Apollo", "bucanero", "Save tool", "https://x/i.png", "https://x/apollo.pkg", "2.50", "22 MB", "Utility"),
        ("BAD00001", "Evil", "x", "<img onerror=1>", "javascript:alert(1)", "file:///c:/x.pkg", "1", "", "Game"),
        ("GOOD0001", "Good", "y", "ok", "", "http://x/good.pkg", "1.0", "", "Game")])
    con.commit(); con.close()


def test_store_catalog_reading(tmp_path):
    import store as S
    p = tmp_path / "store.db"; _fake_catalog(p)
    items = {i["id"]: i for i in S.read_catalog(p)}
    assert set(items) == {"APOL00004", "GOOD0001"}                    # no usable package URL -> skipped
    assert items["GOOD0001"]["image"] == "" and items["APOL00004"]["package"] == "https://x/apollo.pkg"


def test_store_install_uses_catalog_url(client, base, monkeypatch):
    import shutil, store as S
    _fake_catalog(F.DATA / "cache" / "store.db")
    calls = []
    monkeypatch.setattr(F.C, "probe_port", lambda *a, **k: True)
    monkeypatch.setattr(S.R, "rpi_call", lambda ip, path, body, timeout=10: calls.append(body) or {"status": "success", "task_id": 9})
    r = client.post("/api/store/install", base_url=base, json={"id": "APOL00004"}).get_json()
    assert r["ok"] and calls == [{"type": "direct", "packages": ["https://x/apollo.pkg"]}]
    assert not client.post("/api/store/install", base_url=base, json={"id": "NOPE"}).get_json()["ok"]
    (F.DATA / "cache" / "store.db").unlink()


def test_web_catalog_parsing():
    import store as S
    data = {"items": [
        {"titleId": "UDAT99998", "name": "NoBD Toolkit", "description": "d", "categoryLabel": "Utility", "author": "LM",
         "cover": "/images/UDAT99998/cover.png", "consoles": ["ps4"],
         "latest": {"ps4": {"version": "2.05", "sizeLabel": "8.38 MB"}}, "updatedAt": "2026-12-02T02:07:51Z"},
        {"titleId": "PPSA00001", "name": "PS5 only", "consoles": ["ps5"], "latest": {"ps5": {"version": "1"}}},
        {"titleId": "../etc", "consoles": ["ps4"]},                                # bad id: skipped
        {"titleId": "EVIL00001", "consoles": ["ps4"], "cover": "http://192.168.1.1/x.png",
         "name": {"x": 1}, "latest": "junk"},                                     # odd types: no crash
        "junk"]}
    items = {i["id"]: i for i in S.parse_web_catalog(data, "https://pkg-zone.com")}
    assert set(items) == {"UDAT99998", "EVIL00001"}
    u = items["UDAT99998"]
    assert u["package"] == "https://pkg-zone.com/download/ps4/UDAT99998/latest"
    assert u["image"] == "https://pkg-zone.com/images/UDAT99998/cover.png" and u["version"] == "2.05"
    assert items["EVIL00001"]["image"] == "" and items["EVIL00001"]["name"] == "EVIL00001"
    with pytest.raises(S._NotWebCatalog):
        S.parse_web_catalog([1, 2], "https://x")


def test_store_web_catalog_then_store_db_fallback(client, base, monkeypatch, tmp_path):
    import store as S
    client.post("/api/config", base_url=base, json={"app": {"store_source": "https://store.example.org"}})
    web = {"items": [{"titleId": "UDAT99998", "name": "NoBD", "consoles": ["ps4"], "latest": {"ps4": {"version": "2.05"}}}]}
    db = tmp_path / "src.db"; _fake_catalog(db)
    mode = {"web": True}

    def fake_fetch(url, tmp):
        if url.endswith("/api/v1/catalog"):
            if not mode["web"]:
                raise S.urllib.error.HTTPError(url, 404, "not found", {}, None)
            tmp.write_bytes(json.dumps(web).encode())
        else:
            tmp.write_bytes(db.read_bytes())
    monkeypatch.setattr(S, "_fetch", fake_fetch)
    r = client.get("/api/store?refresh=1", base_url=base).get_json()
    assert r["ok"] and [i["id"] for i in r["items"]] == ["UDAT99998"]
    mode["web"] = False                                                   # a source with only a store.db
    r = client.get("/api/store?refresh=1", base_url=base).get_json()
    assert r["ok"] and {i["id"] for i in r["items"]} == {"APOL00004", "GOOD0001"}
    assert not S._json_path().exists()
    client.post("/api/config", base_url=base, json={"app": {"store_source": ""}})
    S._db_path().unlink(missing_ok=True)


def test_store_source_validation(client, base):
    assert not client.post("/api/config", base_url=base, json={"app": {"store_source": "file:///etc"}}).get_json()["ok"]
    assert client.post("/api/config", base_url=base, json={"app": {"store_source": "https://example.org/store"}}).get_json()["ok"]


# ---------------------------------------------------------------- PS5 (etaHEN) layout
def test_ps5_param_json():
    blob = json.dumps({"titleId": "PPSA01234", "contentId": "EP0000-PPSA01234_00-GAME000000000000",
                       "contentVersion": "01.002.000",
                       "localizedParameters": {"defaultLanguage": "en-US", "en-US": {"titleName": "Some PS5 Game"}}}).encode()
    assert F.parse_param_json(blob) == {"title": "Some PS5 Game", "version": "01.00",
                                        "content_id": "EP0000-PPSA01234_00-GAME000000000000", "kind": "game"}


def test_ps5_games_list(client, base, monkeypatch):
    tree = {"/user/app": [("PPSA01234", "dir"), ("CUSA00002", "dir")],
            "/user/app/PPSA01234": [("app0.pkg", "file", 5000)], "/user/app/CUSA00002": [("app.pkg", "file", 7000)],
            "/user/appmeta/PPSA01234": [("param.json", "file", 200), ("icon0.png", "file", 10)],
            "/user/appmeta/CUSA00002": [("param.sfo", "file", 100)],
            "/user/home": [("10000001", "dir")], "/user/home/10000001/savedata_prospero": [("PPSA01234", "dir")],
            "/user/home/10000001/savedata": [("CUSA00002", "dir")]}
    def ls(ftp, p):
        if p not in tree: return None
        return [{"name": e[0], "type": e[1], "size": e[2] if len(e) > 2 else 0, "perms": ""} for e in tree[p]]
    pj = json.dumps({"contentVersion": "02.001.000", "localizedParameters": {"en-US": {"titleName": "PS5 Game"}}}).encode()
    monkeypatch.setattr(F, "ftp_ls_safe", ls)
    monkeypatch.setattr(F, "ftp_read_all", lambda ftp, p: pj if p.endswith(".json") else b"not an sfo")
    monkeypatch.setattr(F, "open_ftp", lambda t: ({}, object()))
    monkeypatch.setattr(F, "ftp_quit", lambda ftp: None)
    r = client.get("/api/games?target=ps5", base_url=base).get_json()
    g = {x["id"]: x for x in r["games"]}
    assert g["PPSA01234"]["title"] == "PS5 Game" and g["PPSA01234"]["version"] == "02.00" and g["PPSA01234"]["saves"] == ["10000001"]
    assert g["CUSA00002"]["saves"] == ["10000001"] and g["CUSA00002"]["size"] == 7000      # bad sfo: still listed


def test_ps5_restore_refused(client, base):
    r = client.post("/api/saves/restore", base_url=base, json={"file": "x/y/z.zip", "target": "ps5"}).get_json()
    assert not r["ok"] and "PS5" in r["error"]


# ---------------------------------------------------------------- v1.4.0 review round 1 fixes
def test_uninstall_and_updates_only_for_ps4(client, base):
    r = client.post("/api/games/uninstall", base_url=base, json={"id": "CUSA00001", "what": "game", "target": "ps5"}).get_json()
    assert not r["ok"] and "PS4" in r["error"]
    assert not client.post("/api/games/updates", base_url=base, json={"games": [], "target": "ps5"}).get_json()["ok"]


def test_editor_keeps_encoding_line_endings_and_bom(client, base, monkeypatch):
    ftp = FakeFTPStore({"/data/w.ini": b"\xef\xbb\xbfa=1\r\nb=2\r\n", "/data/l.txt": b"caf\xe9\r\n"})
    monkeypatch.setattr(A, "ftp_connect", lambda c: ftp)
    r = client.get("/api/ftp/text?target=ps4&path=/data/w.ini", base_url=base).get_json()
    assert r["text"] == "a=1\nb=2\n" and r["crlf"] and r["bom"]
    client.post("/api/ftp/text", base_url=base, json={"path": "/data/w.ini", "text": r["text"] + "c=3\n",
                                                      "encoding": r["encoding"], "crlf": True, "bom": True})
    assert ftp.files["/data/w.ini"] == b"\xef\xbb\xbfa=1\r\nb=2\r\nc=3\r\n"
    r = client.get("/api/ftp/text?target=ps4&path=/data/l.txt", base_url=base).get_json()
    assert r["encoding"] == "latin-1"
    bad = client.post("/api/ftp/text", base_url=base, json={"path": "/data/l.txt", "text": r["text"] + "€",
                                                            "encoding": "latin-1", "crlf": True}).get_json()
    assert not bad["ok"] and ftp.files["/data/l.txt"] == b"caf\xe9\r\n"           # refused, file untouched
    client.post("/api/ftp/text", base_url=base, json={"path": "/data/l.txt", "text": r["text"], "encoding": "latin-1", "crlf": True})
    assert ftp.files["/data/l.txt"] == b"caf\xe9\r\n"                              # round trip is byte-exact


def test_plugins_ini_odd_headers_and_bom():
    import goldhen as G
    ini = "[default]\n/data/GoldHEN/plugins/a.prx\n[CUSA00001] ; afr\n/data/GoldHEN/plugins/afr.prx\n[my-game]\n/data/GoldHEN/plugins/z.prx\n"
    x = G.set_plugin(ini, "default", "/data/GoldHEN/plugins/b.prx", True)
    s, _ = G.parse_ini(x)
    assert s["default"] == {"/data/GoldHEN/plugins/a.prx": True, "/data/GoldHEN/plugins/b.prx": True}
    assert s["CUSA00001"] == {"/data/GoldHEN/plugins/afr.prx": True} and "my-game" not in s
    assert ";/data/GoldHEN/plugins/afr.prx" not in G.set_plugin(ini, "default", "/data/GoldHEN/plugins/afr.prx", False)


def test_store_rejects_views_and_lan_images(tmp_path):
    import sqlite3, store as S
    p = tmp_path / "evil.db"
    con = sqlite3.connect(p)
    con.execute("CREATE VIEW homebrews AS WITH RECURSIVE c(x) AS (SELECT 1 UNION ALL SELECT x+1 FROM c) SELECT x AS id FROM c")
    con.commit(); con.close()
    with pytest.raises(ValueError):
        S.read_catalog(p)
    for url, ok in (("http://192.168.1.1/x.png", False), ("http://127.0.0.1/x", False), ("http://router.local/x", False),
                    ("https://cdn.example.org/i.png", True), ("http://10.0.0.5/x", False)):
        assert bool(S._http_url(url, public_only=True)) is ok


def test_rename_needs_absolute_source(client, base):
    assert not client.post("/api/ftp/op", base_url=base, json={"op": "rename", "path": "data/a", "to": "/data/b"}).get_json()["ok"]


# ---------------------------------------------------------------- v1.4.0 review round 2 fixes
def test_watcher_resets_when_console_switched(monkeypatch):
    w = F.Watcher(); fired = []
    w.fire = lambda: fired.append(1)
    ips = iter(["10.0.0.1"] * 3 + ["10.0.0.2"] * 3)
    ups = iter([False, False, False, True, True, True])                 # A offline, then B (already on)
    monkeypatch.setattr(F.C, "tgt_cfg", lambda t: {"ip": next(ips)})
    monkeypatch.setattr(F, "ping", lambda ip: next(ups))
    for _ in range(6):
        w.tick()
    assert not fired                                                   # switching isn't a boot


def test_fire_skips_if_console_changed(monkeypatch):
    sent = []
    seq = iter(["10.0.0.1", "10.0.0.2", "10.0.0.2", "10.0.0.2"])
    monkeypatch.setattr(F.C, "tgt_cfg", lambda t: {"ip": next(seq), "payload_port": 9090})
    monkeypatch.setattr(F.Watcher, "BOOT_DELAY", 0)
    monkeypatch.setattr(F, "read_favs", lambda: [{"name": "x", "auto": True, "file": "x"}])
    monkeypatch.setattr(F, "send_favourite", lambda *a, **k: sent.append(1) or {"ok": True})
    w = F.Watcher(); monkeypatch.setattr(w, "enabled", lambda: True)
    w.fire()
    assert not sent and "another console" in w.last


def test_plugins_ini_duplicate_sections():
    import goldhen as G
    ini = "[default]\n/data/GoldHEN/plugins/a.prx\n[CUSA00001]\n/x.prx\n[default]\n/data/GoldHEN/plugins/b.prx\n"
    off = G.set_plugin(ini, "default", "/data/GoldHEN/plugins/b.prx", False)
    assert G.parse_ini(off)[0]["default"]["/data/GoldHEN/plugins/b.prx"] is False


def test_editor_mixed_line_endings(client, base, monkeypatch):
    ftp = FakeFTPStore({"/data/m.txt": b"a\r\nb\nc\r\nd\r\n"})
    monkeypatch.setattr(A, "ftp_connect", lambda c: ftp)
    r = client.get("/api/ftp/text?target=ps4&path=/data/m.txt", base_url=base).get_json()
    assert r["mixed"] and r["crlf"]


# ---------------------------------------------------------------- v1.4.0 review round 3 fixes
def test_image_filter_refuses_parser_tricks():
    import store as S
    for u in ("http://127.0.0.%31/a.png", "http://１２７.０.０.１/", "http://192.168.1.1\\@evil.com/x"):
        assert S._http_url(u, public_only=True) == ""
    assert S._http_url("https://cdn.example.org/a%20b.png", public_only=True)     # % in the path is fine


def test_console_switch_stops_freezes_and_frees_old_connection(client, base, monkeypatch):
    (F.DATA / "profiles.json").unlink(missing_ok=True)
    dropped = []
    monkeypatch.setattr(A, "drop_conns", lambda host: dropped.append(host))
    client.post("/api/config", base_url=base, json={"ps4": {"ip": "10.0.0.1"}})
    client.post("/api/profiles/save", base_url=base, json={"target": "ps4", "name": "A"})
    client.post("/api/config", base_url=base, json={"ps4": {"ip": "10.0.0.2"}})
    b = client.post("/api/profiles/save", base_url=base, json={"target": "ps4", "name": "B"}).get_json()["profiles"]
    dropped.clear()
    F.FREEZER.items = [("c", 1, 16, b"\1")]
    F.SCANS["s"] = {"created": 0}
    client.post("/api/profiles/use", base_url=base, json={"id": next(p["id"] for p in b if p["name"] == "A")})
    assert F.FREEZER.items == [] and not F.SCANS and dropped == ["10.0.0.2"]
    assert "10.0.0.2" in A.RETIRED and "10.0.0.1" not in A.RETIRED
    (F.DATA / "profiles.json").unlink(missing_ok=True)


# ---------------------------------------------------------------- v1.4.0 review round 4 fixes
@pytest.fixture(autouse=True)
def _no_retired_consoles():
    yield
    A.RETIRED.clear()


def test_settings_ip_change_forgets_old_console(client, base, monkeypatch):
    dropped = []
    monkeypatch.setattr(A, "drop_conns", lambda host: dropped.append(host))
    client.post("/api/config", base_url=base, json={"ps4": {"ip": "10.0.0.1"}})
    dropped.clear()
    F.FREEZER.items = [("c", 1, 16, b"\1")]
    F.SCANS["s"] = {"created": 0}
    client.post("/api/config", base_url=base, json={"ps4": {"ip": "10.0.0.3"}})
    assert F.FREEZER.items == [] and not F.SCANS and dropped == ["10.0.0.1"] and "10.0.0.1" in A.RETIRED
    client.post("/api/config", base_url=base, json={"app": {"theme": "dark"}})    # no IP change: nothing
    assert dropped == ["10.0.0.1"]


def test_freezer_never_writes_to_another_console(client, base):
    client.post("/api/config", base_url=base, json={"ps4": {"ip": "10.0.0.1"}})
    F.FREEZER.host = "10.0.0.9"                    # values frozen on another console
    F.FREEZER.items = [("c", 1, 16, b"\1")]
    assert not F.FREEZER._same_console(F.FREEZER.host)
    assert F.FREEZER.items == [] and "switched" in F.FREEZER.errors["c"]
    assert F.FREEZER._same_console("10.0.0.1")


def test_retired_console_is_not_reconnected():
    if A.ps4debug is None:
        pytest.skip("ps4debug not installed")
    A.RETIRED.add("10.9.9.9")

    async def use():
        async with A.ps4debug.PS4Debug("10.9.9.9", 744).pool.get_socket():
            pass
    with pytest.raises(ConnectionError):
        A.run_async(use(), 5)


# ---------------------------------------------------------------- v1.4.0 review round 5 fixes
def test_write_history_belongs_to_its_console(client, base):
    client.post("/api/config", base_url=base, json={"ps4": {"ip": "10.0.0.1"}})
    _prove_write(5, "0x10", b"\x07")
    assert F._recently_written(5, "0x10", b"\x07")
    client.post("/api/config", base_url=base, json={"ps4": {"ip": "10.0.0.2"}})
    assert not F._recently_written(5, "0x10", b"\x07")          # A's proof doesn't count on B
    r = client.post("/api/ps4/undo", base_url=base, json={"id": "w0x10"})
    assert r.status_code == 409 and "another console" in r.get_json()["error"]


def test_freezer_survives_a_locked_config(monkeypatch):
    F.FREEZER.items = [("c", 1, 16, b"\1")]
    F.FREEZER.host = "10.0.0.1"
    def boom(_t):
        raise PermissionError("config.json is locked")
    monkeypatch.setattr(F.C, "tgt_cfg", boom)
    monkeypatch.setattr(F.time, "sleep", lambda s: None)
    F.FREEZER._step()                                            # no exception, nothing unfrozen
    assert F.FREEZER.items
    F.FREEZER.items = []


def test_concurrent_switches_retire_the_right_console(client, base, monkeypatch):
    monkeypatch.setattr(A, "drop_conns", lambda host: None)
    client.post("/api/config", base_url=base, json={"ps4": {"ip": "10.0.0.3"}})   # saved: A->B->C
    A.RETIRED.clear()
    A.console_changed("10.0.0.2", "10.0.0.3")                    # B->C handled first
    A.console_changed("10.0.0.1", "10.0.0.2")                    # then the older A->B
    assert A.RETIRED == {"10.0.0.1", "10.0.0.2"}


# ---------------------------------------------------------------- v1.4.0 review round 6 fix
def test_console_switch_cleans_up_with_a_locked_config(monkeypatch):
    dropped = []
    monkeypatch.setattr(A, "drop_conns", lambda host: dropped.append(host))
    def locked():
        raise PermissionError("config.json is locked")
    monkeypatch.setattr(A, "load_config", locked)
    F.SCANS["s"] = {"created": 0}
    A.console_changed("10.0.0.1", "10.0.0.2")
    assert "10.0.0.1" in A.RETIRED and dropped == ["10.0.0.1"] and not F.SCANS


# ---------------------------------------------------------------- v1.4.0 review round 7 fix
def test_odd_param_json_never_crashes():
    for blob in (b'["x"]', b'{"localizedParameters": {"defaultLanguage": "en-US", "en-US": "Foo"}}',
                 b'{"localizedParameters": {"defaultLanguage": ["en-US"]}, "titleId": "PPSA00001"}',
                 b'{"localizedParameters": "x", "contentVersion": 5}'):
        try:
            F.parse_param_json(blob)
        except ValueError:
            pass                                       # skipped like any unreadable file
    good = F.parse_param_json(b'{"localizedParameters": {"defaultLanguage": "en-US", "en-US": {"titleName": "Foo"}},'
                              b' "contentVersion": "01.020.000"}')
    assert good["title"] == "Foo" and good["version"] == "01.02"


# ---------------------------------------------------------------- v1.4.0 review round 10 fix
def test_remote_install_stays_on_its_console(client, base, monkeypatch):
    import remoteinstall as R
    calls = []
    monkeypatch.setattr(R, "rpi_call", lambda host, path, body, **k: calls.append((host, path)) or
                        {"status": "success", "length_total": 100, "transferred_total": 10})
    R.TASKS[77] = {"name": "x.pkg", "token": None, "started": 0, "host": "10.0.0.1"}
    client.post("/api/config", base_url=base, json={"ps4": {"ip": "10.0.0.2"}})     # switched console
    client.get("/api/rpi/progress?task_id=77", base_url=base)
    client.post("/api/rpi/cancel", base_url=base, json={"task_id": 77})
    assert [h for h, _ in calls] == ["10.0.0.1", "10.0.0.1"]
    r = client.post("/api/rpi/cancel", base_url=base, json={"task_id": 4242})       # unknown: never guess
    assert r.status_code == 404 and len(calls) == 2
    R.TASKS.pop(77, None)


# ---------------------------------------------------------------- v1.4.0 review round 11 fix
def test_two_consoles_same_task_number_and_shares():
    import remoteinstall as R
    a = R.add_task("10.0.0.1", 1, {"name": "a.pkg", "token": None, "started": 0})
    b = R.add_task("10.0.0.2", 1, {"name": "b.pkg", "token": None, "started": 0})
    assert a != b and R.TASKS[a]["host"] == "10.0.0.1" and R.TASKS[b]["tid"] == 1
    R.TASKS.pop(a); R.TASKS.pop(b)
    # a running server for console A is never moved away while A's file is shared
    R.SHARES["ta"] = {"path": "x", "name": "a.pkg", "size": 1, "last": time.time(), "sent": 0, "host": "10.0.0.1"}
    saved = dict(R._server)
    R._server.update(srv=object(), ip="10.99.99.99", port=1)
    try:
        with pytest.raises(OSError):
            R._ensure_server("127.0.0.1")
        R.SHARES["ta"]["last"] = time.time() - 3600        # abandoned (page closed): no longer blocks
        R._server.update(srv=None)
        ip, port = R._ensure_server("127.0.0.1")
        R._stop_server()
    finally:
        R._server.clear(); R._server.update(saved); R.SHARES.pop("ta", None)


# ---------------------------------------------------------------- back up all saves
def _ndjson_lines(data):
    return [json.loads(l) for l in data.decode().splitlines() if l.strip()]


@pytest.fixture
def backup_all_fakes(monkeypatch):
    """A console with one user and two save folders (plus junk the endpoint must skip)."""
    calls = {"open": 0, "quit": 0, "backup": []}

    class FakeFTP:
        pass

    def fake_open(target):
        calls["open"] += 1
        return {}, FakeFTP()

    def fake_ls(ftp, path):
        if path == "/user/home/1000abcd/savedata":
            return [{"name": "TESTALL01", "type": "dir", "size": 0},
                    {"name": "TESTALL02", "type": "dir", "size": 0},
                    {"name": "bad id!", "type": "dir", "size": 0},          # not a title ID: skipped
                    {"name": "TESTALL03", "type": "file", "size": 5}]       # a file, not a save folder
        return None                                                           # no savedata_prospero

    def fake_backup(ftp, gid, uid, user="", title="", note="", auto=False, tag=None):
        calls["backup"].append({"gid": gid, "uid": uid, "user": user, "title": title, "tag": tag})
        path = F._backup_dir(gid, uid) / f"{gid}_test_{tag}.zip"
        with zipfile.ZipFile(path, "w") as z:
            z.writestr("savedata/sdimg_a", b"save " + gid.encode())
        return path, [("savedata/sdimg_a", 10)]

    monkeypatch.setattr(F, "open_ftp", fake_open)
    monkeypatch.setattr(F, "ftp_quit", lambda ftp: calls.__setitem__("quit", calls["quit"] + 1))
    monkeypatch.setattr(F, "_usernames", lambda ftp: {"1000abcd": "alice"})
    monkeypatch.setattr(F, "ftp_ls_safe", fake_ls)
    monkeypatch.setattr(F, "do_backup", fake_backup)
    monkeypatch.setattr(F, "_games_cache", lambda: {"TESTALL01": {"title": "Game One"},
                                                    "patch:TESTALL02": {"title": "x"}})
    monkeypatch.setattr(F, "notify_user", lambda *a, **k: None)
    root = F.DATA / "backups"
    before = set((root / "_all").glob("*")) if (root / "_all").exists() else set()
    yield calls
    import shutil
    for gid in ("TESTALL01", "TESTALL02"):
        shutil.rmtree(root / gid, ignore_errors=True)
    if (root / "_all").exists():
        for p in (root / "_all").glob("*"):
            if p not in before:
                p.unlink()


def test_backup_all_streams_progress_and_bundle(client, base, backup_all_fakes):
    calls = backup_all_fakes
    r = client.post("/api/saves/backup-all", base_url=base, json={})
    assert r.status_code == 200
    lines = _ndjson_lines(r.data)
    assert lines[0] == {"total": 2}
    prog = [l for l in lines if "done" in l]
    assert [(p["done"], p["id"], p["user"], p["files"]) for p in prog] == [
        (1, "TESTALL01", "alice", 1), (2, "TESTALL02", "alice", 1)]
    end = lines[-1]
    assert end["finished"] and end["count"] == 2 and end["failed"] == []
    assert end["bundle"].startswith("_all/all-saves_") and end["bundle"].endswith(".zip")
    # titles come from the games cache; a patch entry never names a game
    assert [(c["title"], c["tag"]) for c in calls["backup"]] == [("Game One", "all"), ("", "all")]
    bundle = F.DATA / "backups" / end["bundle"]
    with zipfile.ZipFile(bundle) as z:
        names = sorted(z.namelist())
    assert names == ["TESTALL01/1000abcd/TESTALL01_test_all.zip", "TESTALL02/1000abcd/TESTALL02_test_all.zip"]
    assert not list(bundle.parent.glob("*.part"))
    assert not F.SAVE_LOCK.locked() and calls["quit"] >= 1


def test_backup_all_lock_released_when_client_stops_early(client, base, backup_all_fakes):
    r = client.post("/api/saves/backup-all", base_url=base, json={}, buffered=False)
    it = iter(r.response)
    assert json.loads(next(it)) == {"total": 2}
    assert F.SAVE_LOCK.locked()                                       # the job is still running
    r.close()                                                         # the page went away
    assert not F.SAVE_LOCK.locked()
    assert len(backup_all_fakes["backup"]) <= 1                       # stopped, didn't carry on


def test_backup_all_lock_released_when_never_read(client, base, backup_all_fakes):
    r = client.post("/api/saves/backup-all", base_url=base, json={}, buffered=False)
    r.close()                                                         # closed before the first line
    assert not F.SAVE_LOCK.locked() and backup_all_fakes["quit"] == 1


def test_backup_all_lost_connection_is_fatal_and_releases(client, base, backup_all_fakes, monkeypatch):
    calls = backup_all_fakes
    first = F.open_ftp

    def flaky_open(target):
        if calls["open"]:
            raise OSError("console went away")
        return first(target)
    monkeypatch.setattr(F, "open_ftp", flaky_open)
    monkeypatch.setattr(F, "do_backup", lambda *a, **k: (_ for _ in ()).throw(F.ftplib.error_temp("421 timeout")))
    lines = _ndjson_lines(client.post("/api/saves/backup-all", base_url=base, json={}).data)
    assert lines[1]["error"].startswith("421") and lines[-1]["fatal"]
    assert "lost the FTP connection" in lines[-1]["error"]
    assert not any(l.get("finished") for l in lines)
    assert not F.SAVE_LOCK.locked()


def test_backup_all_refused_while_another_save_job_runs(client, base, backup_all_fakes):
    F.SAVE_LOCK.acquire()
    try:
        r = client.post("/api/saves/backup-all", base_url=base, json={})
        assert r.status_code == 409 and "another save" in r.get_json()["error"]
        assert backup_all_fakes["open"] == 0                          # never even connected
    finally:
        F.SAVE_LOCK.release()


def test_backup_all_connect_failure_releases_lock(client, base, monkeypatch):
    monkeypatch.setattr(F, "open_ftp", lambda t: (_ for _ in ()).throw(OSError("no route")))
    r = client.post("/api/saves/backup-all", base_url=base, json={})
    assert r.status_code == 502 and not F.SAVE_LOCK.locked()


# ---------------------------------------------------------------- store: download a .pkg to this PC
@pytest.fixture
def store_dl(client, base, monkeypatch, tmp_path):
    import io
    import store as S
    S._json_path().unlink(missing_ok=True)
    _fake_catalog(S._db_path())
    pkgs = tmp_path / "pkgs"
    pkgs.mkdir()
    assert client.post("/api/config", base_url=base, json={"ps4": {"pkg_dirs": [str(pkgs)]}}).get_json()["ok"]
    state = {"body": b"", "opened": [], "handlers": []}

    class Resp:
        def __init__(self, body):
            self._b = io.BytesIO(body)
            self.headers = {"Content-Length": str(len(body))}

        def read(self, n=-1):
            return self._b.read(n)

        def close(self):
            pass

    class Opener:
        def open(self, req, timeout=None):
            state["opened"].append(req.full_url)
            return Resp(state["body"])

    def fake_build_opener(*handlers):
        state["handlers"].extend(handlers)
        return Opener()
    monkeypatch.setattr(S.urllib.request, "build_opener", fake_build_opener)
    monkeypatch.setattr(S.urllib.request, "urlopen", lambda *a, **k: pytest.fail("real network call"))
    yield pkgs, state
    S._db_path().unlink(missing_ok=True)


def test_store_download_saves_pkg(client, base, store_dl):
    import store as S
    pkgs, state = store_dl
    state["body"] = b"\x7fCNT" + b"\0" * 5000
    lines = _ndjson_lines(client.post("/api/store/download", base_url=base, json={"id": "APOL00004"}).data)
    assert lines[0]["name"] == "Apollo" and lines[0]["total"] == 5004
    end = lines[-1]
    assert end.get("finished") and end["name"] == "APOL00004_v2.50.pkg" and end["got"] == 5004
    assert state["opened"] == ["https://x/apollo.pkg"] and S._PublicRedirects in state["handlers"]
    assert (pkgs / "APOL00004_v2.50.pkg").read_bytes() == state["body"]
    assert sorted(p.name for p in pkgs.iterdir()) == ["APOL00004_v2.50.pkg"]       # no .part left
    assert S._dl_lock.acquire(blocking=False)                                      # lock freed
    S._dl_lock.release()


@pytest.mark.parametrize("body,needle", [
    (b"<html>bot check</html>", "isn't a PS4 package"),
    (b"\x7fCN", "empty"),                                       # shorter than the magic
])
def test_store_download_rejects_non_pkg(client, base, store_dl, body, needle):
    import store as S
    pkgs, state = store_dl
    state["body"] = body
    lines = _ndjson_lines(client.post("/api/store/download", base_url=base, json={"id": "APOL00004"}).data)
    assert needle in lines[-1]["error"] and not any(l.get("finished") for l in lines)
    assert list(pkgs.iterdir()) == []
    assert S._dl_lock.acquire(blocking=False)
    S._dl_lock.release()


def test_store_download_needs_folder_and_known_item(client, base, store_dl):
    pkgs, state = store_dl
    r = client.post("/api/store/download", base_url=base, json={"id": "NOPE00001"})
    assert r.status_code == 404
    client.post("/api/config", base_url=base, json={"ps4": {"pkg_dirs": []}})
    r = client.post("/api/store/download", base_url=base, json={"id": "APOL00004"}).get_json()
    assert not r["ok"] and "package folder" in r["error"]
    assert state["opened"] == []


@pytest.mark.parametrize("newurl,ok", [
    ("http://192.168.1.1/x.pkg", False),
    ("http://127.0.0.1:8777/api/config", False),
    ("http://localhost/x.pkg", False),
    ("http://[::1]/x.pkg", False),
    ("http://2130706433/x.pkg", False),                          # 127.0.0.1 as one number
    ("http://10.0.0.5/x.pkg", False),
    ("http://169.254.169.254/latest", False),
    ("http://router.lan/x.pkg", False),
    ("file:///c:/windows/win.ini", False),
    ("https://cdn.example.org/x.pkg", True),
])
def test_store_download_redirects_stay_public(newurl, ok):
    import urllib.request
    import store as S
    h = S._PublicRedirects()
    req = urllib.request.Request("https://x.example/apollo.pkg")
    if ok:
        assert h.redirect_request(req, None, 302, "Found", {}, newurl).full_url == newurl
    else:
        with pytest.raises(ValueError):
            h.redirect_request(req, None, 302, "Found", {}, newurl)


# ---------------------------------------------------------------- one-click self-update
@pytest.fixture
def self_update(monkeypatch, tmp_path):
    import hashlib
    import io
    import subprocess
    import sys
    exe = tmp_path / "PS-Homebrew-Dashboard-v1.0.0.exe"
    exe.write_bytes(b"MZ old")
    name = "PS-Homebrew-Dashboard-v99.0.0.exe"
    st = {"body": b"MZ" + b"\x90" * 3000, "digest": None, "url": None, "popen": [], "timers": [],
          "downloads": [], "api": 0, "dir": tmp_path, "name": name}

    def release():
        body = st["body"]
        return {"tag_name": "v99.0.0", "assets": [{
            "name": name, "size": len(body),
            "digest": st["digest"] or "sha256:" + hashlib.sha256(body).hexdigest(),
            "browser_download_url": st["url"] or f"https://github.com/{F.C.REPO}/releases/download/v99.0.0/{name}"}]}

    def fake_urlopen(req, timeout=None):
        st["api"] += 1
        assert req.full_url == f"https://api.github.com/repos/{F.C.REPO}/releases/latest"
        return io.BytesIO(json.dumps(release()).encode())

    class Opener:
        def open(self, req, timeout=None):
            st["downloads"].append(req.full_url)
            return io.BytesIO(st["body"])

    class FakeTimer:
        def __init__(self, *a, **k):
            st["timers"].append(a)

        def start(self):
            pass                                                   # never os._exit in tests

        def cancel(self):
            pass

    monkeypatch.setattr(F, "_can_self_update", lambda: True)
    monkeypatch.setattr(F.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(F.urllib.request, "build_opener", lambda *h: Opener())
    monkeypatch.setattr(sys, "executable", str(exe))
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: st["popen"].append((a, k)))
    monkeypatch.setattr(subprocess, "DETACHED_PROCESS", 8, raising=False)            # Linux CI
    monkeypatch.setattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 512, raising=False)
    monkeypatch.setattr(threading, "Timer", FakeTimer)
    monkeypatch.setattr(F.os, "_exit", lambda code=0: pytest.fail("os._exit called"))
    yield st
    # a successful install keeps these held until the (faked) exit: free them for the next test
    import store
    import ghextras
    stopping = F._STOPPING.is_set()
    F._STOPPING.clear()
    if stopping:
        for lk in (F.SAVE_LOCK, store._dl_lock, ghextras._dl_lock, F._self_update_lock):
            if lk.locked():
                lk.release()


def test_update_install_refused_when_not_frozen(client, base, monkeypatch):
    import sys
    monkeypatch.delattr(sys, "frozen", raising=False)
    monkeypatch.setattr(F.urllib.request, "urlopen", lambda *a, **k: pytest.fail("network call"))
    monkeypatch.setattr(F.urllib.request, "build_opener", lambda *a, **k: pytest.fail("network call"))
    r = client.post("/api/update/install", base_url=base, json={}).get_json()
    assert r["ok"] is False and "Windows .exe" in r["error"]


def test_update_install_downloads_checks_and_starts(client, base, self_update):
    st = self_update
    r = client.post("/api/update/install", base_url=base, json={})
    j = r.get_json()
    assert r.status_code == 200 and j["ok"] and j["version"] == "99.0.0" and j["checked"] is True
    dest = st["dir"] / st["name"]
    assert dest.read_bytes() == st["body"] and j["file"] == str(dest)
    assert not list(st["dir"].glob("*.part"))
    assert len(st["popen"]) == 1
    args, kw = st["popen"][0]
    assert kw["env"]["PSHD_NEW"] == str(dest) and str(dest) not in " ".join(args[0])   # path never in the command
    assert len(st["timers"]) == 1
    # until the exit: no second update, no new save job or download, no other change
    assert F._self_update_lock.locked() and F.SAVE_LOCK.locked() and F._STOPPING.is_set()
    r = client.post("/api/update/install", base_url=base, json={})
    assert r.status_code == 503 and len(st["popen"]) == 1
    assert client.post("/api/config", base_url=base, json={}).status_code == 503
    assert client.get("/api/config", base_url=base).status_code == 200


def test_update_install_reuses_checked_download(client, base, self_update):
    st = self_update
    (st["dir"] / st["name"]).write_bytes(st["body"])                     # an earlier try got it
    st["body"] = b"MZ" + b"\0" * 10                                       # a re-download would fail the checks
    r = client.post("/api/update/install", base_url=base, json={}).get_json()
    assert r["ok"] and len(st["popen"]) == 1


@pytest.mark.parametrize("change,needle", [
    ({"digest": "sha256:" + "0" * 64}, "checksum"),
    ({"body": b"<html>not an exe</html>"}, "Windows program"),
])
def test_update_install_rejects_bad_download(client, base, self_update, change, needle):
    st = self_update
    st.update(change)
    r = client.post("/api/update/install", base_url=base, json={})
    j = r.get_json()
    assert r.status_code == 502 and j["ok"] is False and needle in j["error"]
    assert sorted(p.name for p in st["dir"].iterdir()) == ["PS-Homebrew-Dashboard-v1.0.0.exe"]   # no .exe/.part
    assert st["popen"] == [] and st["timers"] == []
    assert F._self_update_lock.acquire(blocking=False)
    F._self_update_lock.release()


@pytest.mark.parametrize("url", [
    "https://evil.example/PS-Homebrew-Dashboard-v99.0.0.exe",
    "https://github.com/someone-else/fork/releases/download/v99.0.0/PS-Homebrew-Dashboard-v99.0.0.exe",
    "http://github.com/{repo}/releases/download/v99.0.0/PS-Homebrew-Dashboard-v99.0.0.exe",
])
def test_update_install_refuses_foreign_asset_url(client, base, self_update, url):
    st = self_update
    st["url"] = url.format(repo=F.C.REPO)
    r = client.post("/api/update/install", base_url=base, json={})
    assert r.status_code == 404 and r.get_json()["ok"] is False
    assert st["downloads"] == [] and st["popen"] == [] and st["timers"] == []


def test_update_install_waits_for_save_jobs(client, base, self_update):
    F.SAVE_LOCK.acquire()
    try:
        assert client.post("/api/update/install", base_url=base, json={}).status_code == 409
    finally:
        F.SAVE_LOCK.release()
    assert self_update["api"] == 0 and self_update["popen"] == []


def test_update_install_only_from_this_pc(lan, base, monkeypatch):
    pc, phone, url = lan
    asked = []
    monkeypatch.setattr(F, "_can_self_update", lambda: asked.append(1) or True)
    assert phone.post("/api/update/install", base_url=url, json={}).status_code == 403
    code = pc.post("/api/access/code", base_url=base).get_json()["code"]          # even a paired phone
    assert phone.post("/api/pair", base_url=url, json={"code": code}).get_json()["ok"]
    r = phone.post("/api/update/install", base_url=url, json={})
    assert r.status_code == 403 and "from the PC" in r.get_json()["error"]
    assert asked == []
