"""GoldHEN game patches, cheat downloads, trophies (offline: FTP and GitHub are faked)."""
import ftplib
import io
import sqlite3
import zipfile

import pytest

import features as F
import ghextras as G

XML = b"""<?xml version="1.0" encoding="utf-8"?>
<Patch>
  <TitleID><ID>CUSA00001</ID></TitleID>
  <Metadata Title="Some Game" Name="60 FPS" Note="needs 1.01" Author="me" PatchVer="1.0" AppVer="01.01" AppElf="eboot.bin">
    <PatchList><Line Type="bytes" Address="0x00400000" Value="9090"/><Line Type="byte" Address="0x00400010" Value="0x01"/></PatchList>
  </Metadata>
  <Metadata Title="Some Game" Name="Skip intro" Note="" Author="you" PatchVer="1.0" AppVer="01.01" AppElf="eboot.bin">
    <PatchList><Line Type="byte" Address="0x00500000" Value="0x00"/></PatchList>
  </Metadata>
</Patch>"""


def test_djb2_matches_the_plugin():
    # hash = hash * 33 ^ c, 64-bit, start 5381
    assert G.djb2("") == 5381
    assert G.djb2("a") == (5381 * 33) ^ 97
    assert G.djb2("x" * 50) < 2 ** 64


def test_parse_patch_xml_and_refuse_dtd():
    m = G.parse_patch_xml(XML)
    assert [p["name"] for p in m] == ["60 FPS", "Skip intro"] and m[0]["lines"] == 2 and m[0]["app_ver"] == "01.01"
    with pytest.raises(ValueError):
        G.parse_patch_xml(b'<!DOCTYPE x [<!ENTITY a "aaaa">]><Patch>&a;</Patch>')


class FakeFTP:
    def __init__(self, files):
        self.files = files                       # path -> bytes

    def retrbinary(self, cmd, cb):
        path = cmd[5:]
        if path not in self.files:
            raise ftplib.error_perm("550 not found")
        cb(self.files[path])

    def storbinary(self, cmd, src):
        self.files[cmd[5:]] = src.read()

    def mkd(self, p):
        pass


@pytest.fixture
def ftp(monkeypatch):
    fake = FakeFTP({})

    def ls(_f, path):
        pre = path.rstrip("/") + "/"
        names = {p[len(pre):].split("/")[0] for p in fake.files if p.startswith(pre)}
        return [{"name": n, "type": "file", "size": 1} for n in names] if names else None
    monkeypatch.setattr(F, "open_ftp", lambda target="ps4": ({}, fake))
    monkeypatch.setattr(F, "ftp_quit", lambda f: None)
    monkeypatch.setattr(F, "ftp_ls_safe", ls)
    return fake


@pytest.fixture
def patch_db(monkeypatch, tmp_path):
    z = tmp_path / "patch1.zip"
    with zipfile.ZipFile(z, "w") as zf:
        zf.writestr("patches/xml/CUSA00001.xml", XML)
    monkeypatch.setattr(G, "_zip_path", lambda: z)
    return z


def test_patches_install_and_toggle(client, base, ftp, patch_db):
    r = client.get("/api/patches", base_url=base).get_json()
    assert r["ok"] and r["titles"] == ["CUSA00001"]
    r = client.get("/api/patches?title=CUSA00001", base_url=base).get_json()
    assert r["ok"] and not r["on_console"] and r["in_db"] and r["patches"] == []
    r = client.post("/api/patches/install", base_url=base, json={"title": "CUSA00001"}).get_json()
    assert r["ok"] and len(r["patches"]) == 2
    assert ftp.files["/data/GoldHEN/patches/xml/CUSA00001.xml"] == XML
    h = r["patches"][0]["hash"]
    want = G.djb2("Some Game60 FPS01.01/data/GoldHEN/patches/xml/CUSA00001.xmleboot.bin")
    assert h == f"0x{want:016x}"
    r = client.post("/api/patches/set", base_url=base, json={"title": "CUSA00001", "hash": h, "enabled": True}).get_json()
    assert r["ok"] and ftp.files[f"/data/GoldHEN/patches/settings/{h}.txt"] == b"1\n"
    r = client.get("/api/patches?title=CUSA00001", base_url=base).get_json()
    assert r["patches"][0]["enabled"] and not r["patches"][1]["enabled"] and r["verified"] and not r["db_differs"]


def test_patch_set_refuses_unknown_hash_and_bad_ids(client, base, ftp, patch_db):
    client.post("/api/patches/install", base_url=base, json={"title": "CUSA00001"})
    n = len(ftp.files)
    for body in ({"title": "CUSA00001", "hash": "0x" + "0" * 16},
                 {"title": "CUSA00001", "hash": "../../x"},
                 {"title": "../etc", "hash": "0x" + "0" * 16}):
        assert not client.post("/api/patches/set", base_url=base, json=body).get_json()["ok"]
    assert len(ftp.files) == n


def test_patch_hash_follows_files_goldhen_made(client, base, ftp, patch_db):
    """If GoldHEN hashes the /user/data path, its switch files are the ones we use."""
    ftp.files["/data/GoldHEN/patches/xml/CUSA00001.xml"] = XML
    meta = G.parse_patch_xml(XML)[0]
    alt = f"0x{G.patch_hash(meta, '/user/data/GoldHEN/patches/xml/CUSA00001.xml'):016x}"
    ftp.files[f"/data/GoldHEN/patches/settings/{alt}.txt"] = b"1\n"
    r = client.get("/api/patches?title=CUSA00001", base_url=base).get_json()
    assert r["verified"] and r["patches"][0]["hash"] == alt and r["patches"][0]["enabled"]


def test_github_only_downloads():
    assert G._host_ok("https://raw.githubusercontent.com/GoldHEN/x")
    for bad in ("http://github.com/x", "https://github.com.evil.org/x", "https://192.168.1.1/x", "file:///c:/x"):
        assert not G._host_ok(bad)
    with pytest.raises(ValueError):
        G._GithubOnly().redirect_request(None, None, 302, "", {}, "https://evil.example/x")


def test_cheat_repo_lists_and_downloads(client, base, ftp, monkeypatch):
    index = "CUSA00001_01.01.json=Some Game\nCUSA00001_01.02.json=Some Game\nCUSA09999_01.00.json=Other\n../x.json=bad\n"
    got = []

    def fake_get(url, limit, timeout=30):
        got.append(url)
        if url.endswith("json.txt"):
            return index.encode()
        return b'{"name":"Some Game","id":"CUSA00001","version":"01.01","mods":[{"name":"inf hp","memory":[]}]}'
    monkeypatch.setattr(G, "_get", fake_get)
    G._index.update(at=0, items={})
    r = client.get("/api/cheatrepo?ids=CUSA00001&console=1&refresh=1", base_url=base).get_json()
    assert r["ok"] and [i["file"] for i in r["items"]] == ["CUSA00001_01.01.json", "CUSA00001_01.02.json"] and r["total"] == 3
    r = client.post("/api/cheatrepo/get", base_url=base, json={"file": "CUSA00001_01.01.json"}).get_json()
    assert r["ok"] and r["mods"] == 1 and "/data/GoldHEN/cheats/json/CUSA00001_01.01.json" in ftp.files
    assert not client.post("/api/cheatrepo/get", base_url=base, json={"file": "../x.json"}).get_json()["ok"]
    assert not client.post("/api/cheatrepo/get", base_url=base, json={"file": "CUSA07777_01.00.json"}).get_json()["ok"]
    G._index.update(at=0, items={})
    (F.DATA / "cache" / "cheats_json.txt").unlink(missing_ok=True)


def _trophy_db(path):
    db = sqlite3.connect(path)
    db.execute("CREATE TABLE tbl_trophy_title (id INTEGER, trophy_title_id TEXT, title TEXT, status INTEGER,"
               " trophy_num INTEGER, unlocked_trophy_num INTEGER, progress INTEGER, unlocked_platinum_num INTEGER)")
    db.execute("CREATE TABLE tbl_trophy_flag (title_id INTEGER, trophyid INTEGER, groupid INTEGER, title TEXT,"
               " description TEXT, grade INTEGER, unlocked INTEGER, hidden INTEGER, time_unlocked TEXT)")
    db.execute("INSERT INTO tbl_trophy_title VALUES (7, 'NPWR00001_00', 'Some Game', 0, 2, 1, 50, 0)")
    db.execute("INSERT INTO tbl_trophy_title VALUES (8, 'NPWR00002_00', 'Deleted', 1, 1, 0, 0, 0)")
    db.execute("INSERT INTO tbl_trophy_flag VALUES (7, 0, 0, 'First', 'do it', 4, 1, 0, '2026-01-02T03:04:05.00Z')")
    db.execute("INSERT INTO tbl_trophy_flag VALUES (7, 1, 0, 'Secret', 'spoiler', 1, 0, 1, '0001-01-01T00:00:00.00Z')")
    db.commit()
    db.close()


def test_trophies(client, base, ftp, monkeypatch, tmp_path):
    src = tmp_path / "t.db"
    _trophy_db(src)
    ftp.files["/user/home/1234abcd/trophy/db/trophy_local.db"] = src.read_bytes()
    monkeypatch.setattr(F, "_usernames", lambda f: {"1234abcd": "Player"})
    monkeypatch.setattr(G, "_trophy_copy", lambda uid: tmp_path / f"{uid}.db")
    r = client.get("/api/trophies", base_url=base).get_json()
    assert r["ok"] and r["user"] == "1234abcd" and [t["title"] for t in r["titles"]] == ["Some Game"]
    r = client.get("/api/trophies/list?user=1234abcd&id=7", base_url=base).get_json()
    first, secret = r["trophies"]
    assert first["grade"] == "bronze" and first["unlocked"] and first["time_unlocked"].startswith("2026")
    assert secret["grade"] == "platinum" and not secret["unlocked"] and secret["description"] == "(hidden trophy)"
    assert secret["time_unlocked"] == ""
    assert not client.get("/api/trophies/list?user=../x&id=7", base_url=base).get_json()["ok"]
    ftp.files["/user/home/1234abcd/trophy/db/trophy_local.db"] = b"encrypted junk"
    assert not client.get("/api/trophies", base_url=base).get_json()["ok"]


def test_store_downloads_refuse_local_addresses():
    """The address actually connected to is checked, not just the URL text."""
    import socket
    import store as S
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    try:
        with pytest.raises(OSError):
            S._public_socket(srv.getsockname(), timeout=2)
        with pytest.raises(Exception):
            S.public_opener().open(f"http://localhost:{srv.getsockname()[1]}/x.pkg", timeout=2)
    finally:
        srv.close()


def test_update_waits_for_running_transfers(client, base, monkeypatch):
    import lifetime
    monkeypatch.setattr(F, "_can_self_update", lambda: True)
    monkeypatch.setattr(lifetime, "open_requests", lambda: [{"path": "/api/store/download", "secs": 5}])
    r = client.post("/api/update/install", base_url=base)
    assert r.status_code == 409 and "/api/store/download" in r.get_json()["error"]
