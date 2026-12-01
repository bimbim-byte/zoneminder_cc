#!/usr/bin/env python3
"""Verifikasi zm_purge.py tanpa Docker dan tanpa Flask.

Host pengembangan ini tidak punya Flask/PyMySQL, dan container
`camera-dashboard` tidak bisa di-rebuild dari sesi ini (docker.sock permission
denied). Supaya logika yang menyentuh database dan ZoneMinder tetap TERUJI,
skrip ini:

  1. Menyuntikkan modul `pymysql` palsu (in-memory) ke sys.modules.
     Tabel Filters/Events/Storage memakai skema ASLI ZM 1.38.6
     (db/zm_create.sql.in) dan baris PurgeWhenFull yang juga asli.
  2. Membaca storage NYATA dari server lewat /zm/api/storage.json (stdlib
     urllib, sertifikat self-signed dimatikan), memakai kredensial dari .env.
     Bila server tidak terjangkau, bagian itu ditandai GAGAL - bukan lulus.
  3. Memanggil status(), read_filter(), save_filter(), run_once(),
     update_disk_space() lalu memeriksa hasilnya.

Jalankan dari root repo:
    python3 html_dashboard/_verify_zm_purge.py
"""
from __future__ import annotations

import json
import os
import pathlib
import re
import ssl
import sys
import types
import urllib.parse
import urllib.request

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

FILTER_COLS = {
    "Id", "Name", "UserId", "ExecuteInterval", "Query_json", "AutoArchive",
    "AutoUnarchive", "AutoVideo", "AutoUpload", "AutoEmail", "AutoMessage",
    "AutoExecute", "AutoDelete", "AutoMove", "AutoCopy", "UpdateDiskSpace",
    "Background", "Concurrent", "LockRows",
}
STORAGE_COLS = {"Id", "Path", "Name", "Type", "DiskSpace", "Scheme",
                "ServerId", "DoDelete", "Enabled"}

DB = {
    "Filters": {"rows": []},
    "Events": {"rows": []},
    "Storage": {"rows": []},
}

# Baris PurgeWhenFull ASLI dari db/zm_create.sql.in (ZM 1.38.6).
ORIGINAL_QUERY = (
    '{"sort_field":"Id","terms":[{"val":0,"attr":"Archived","op":"="},'
    '{"cnj":"and","val":95,"attr":"DiskPercent","op":">="},'
    '{"cnj":"and","obr":"0","attr":"EndDateTime","op":"IS NOT",'
    '"val":"NULL","cbr":"0"}],"limit":100,"sort_asc":1}'
)

EXECUTED = []
DELETED = []
RESULTS = []


class FakeCursor:
    def __init__(self, store):
        self.store = store
        self.result = []

    def execute(self, sql, params=None):
        params = tuple(params or ())
        EXECUTED.append((" ".join(sql.split()), params))
        flat = " ".join(sql.split())

        if "information_schema.COLUMNS" in flat:
            table = params[0]
            cols = FILTER_COLS if table == "Filters" else STORAGE_COLS
            self.result = [{"c": c} for c in sorted(cols)]
            return

        if "information_schema.tables" in flat:
            self.result = [{"bytes": 15123456, "tables": 42}]
            return

        if flat.startswith("SELECT Id, Name, Background") and "FROM Filters" in flat:
            name = params[0]
            picked = [dict(r) for r in self.store["Filters"]["rows"]
                      if r["Name"] == name][:1]
            # Modul membaca kolom Query dengan alias `QueryJson`; MySQL
            # mengembalikan alias itu, jadi harness harus menirunya.
            for row in picked:
                row["QueryJson"] = row.get("Query_json")
            self.result = picked
            return

        if flat.startswith("SELECT Id, Name, Background, ExecuteInterval"):
            name = params[0]
            self.result = [{"Id": r["Id"], "Name": r["Name"],
                            "Background": r["Background"],
                            "ExecuteInterval": r["ExecuteInterval"],
                            "AutoDelete": r["AutoDelete"]}
                           for r in self.store["Filters"]["rows"]
                           if r["Name"] == name][:1]
            return

        if flat.startswith("SELECT Id, `") and "FROM Filters" in flat:
            name = params[0]
            self.result = [{"Id": r["Id"], "QueryJson": r["Query_json"]}
                           for r in self.store["Filters"]["rows"]
                           if r["Name"] == name][:1]
            return

        if flat.startswith("UPDATE Filters SET"):
            query_json, interval, background, row_id = params
            for row in self.store["Filters"]["rows"]:
                if row["Id"] == row_id:
                    row["Query_json"] = query_json
                    row["ExecuteInterval"] = interval
                    row["Background"] = background
            self.result = []
            return

        if flat.startswith("SELECT COUNT(*) AS n"):
            rows = self.store["Events"]["rows"]
            self.result = [{
                "n": len(rows),
                "bytes": sum(int(r.get("DiskSpace") or 0) for r in rows),
                "unknown_size": sum(1 for r in rows if r.get("DiskSpace") is None),
                "archived": sum(1 for r in rows if r.get("Archived")),
                "finished": sum(1 for r in rows if r.get("EndDateTime")),
            }]
            return

        if flat.startswith("SELECT Id, MonitorId, COALESCE(DiskSpace,0) AS DiskSpace"):
            limit = int(params[0])
            picked = [{"Id": r["Id"], "MonitorId": r["MonitorId"],
                       "DiskSpace": r.get("DiskSpace") or 0,
                       "StartDateTime": r.get("StartDateTime")}
                      for r in self.store["Events"]["rows"]
                      if not r.get("Archived") and r.get("EndDateTime")
                      and not r.get("Locked")]
            self.result = picked[:limit]
            return

        if flat.startswith("SELECT StorageId, COALESCE(SUM(DiskSpace),0) AS bytes"):
            totals = {}
            for row in self.store["Events"]["rows"]:
                sid = row.get("StorageId")
                if sid is None:
                    continue
                totals[sid] = totals.get(sid, 0) + int(row.get("DiskSpace") or 0)
            self.result = [{"StorageId": k, "bytes": v} for k, v in totals.items()]
            return

        if flat.startswith("UPDATE Storage SET DiskSpace"):
            value, storage_id = params
            for row in self.store["Storage"]["rows"]:
                if row["Id"] == storage_id:
                    row["DiskSpace"] = value
            self.result = []
            return

        raise AssertionError("SQL tidak dikenali harness: " + flat[:120])

    def fetchone(self):
        return self.result[0] if self.result else None

    def fetchall(self):
        return list(self.result)

    def close(self):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class FakeConnection:
    def __init__(self, store):
        self.store = store
        self.commits = 0

    def cursor(self):
        return FakeCursor(self.store)

    def commit(self):
        self.commits += 1

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def install_fake_pymysql():
    module = types.ModuleType("pymysql")
    module.__version__ = "fake-1.1.1"
    module.cursors = types.SimpleNamespace(DictCursor=object)
    module.connect = lambda **kwargs: FakeConnection(DB)
    sys.modules["pymysql"] = module
    return module


SSL_CTX = ssl.create_default_context()
SSL_CTX.check_hostname = False
SSL_CTX.verify_mode = ssl.CERT_NONE
ZM_BASE = os.environ.get("ZM_VERIFY_BASE", "https://localhost")


def load_env():
    env_path = HERE.parent / ".env"
    values = {}
    if env_path.is_file():
        for line in env_path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            values[key.strip()] = value.strip()
    return values


def http_json(url, data=None):
    payload = urllib.parse.urlencode(data).encode() if data else None
    request = urllib.request.Request(url, data=payload)
    with urllib.request.urlopen(request, context=SSL_CTX, timeout=10) as resp:
        return json.loads(resp.read().decode("utf-8"))


def make_real_get():
    env = load_env()
    user, password = env.get("ZM_USER", "admin"), env.get("ZM_PASS", "")
    state = {}

    def getter(path):
        if not state.get("token"):
            data = http_json(f"{ZM_BASE}/zm/api/host/login.json",
                             {"user": user, "pass": password})
            state["token"] = data.get("access_token") or ""
        sep = "&" if "?" in path else "?"
        return http_json(f"{ZM_BASE}/zm/api/{path}{sep}token={state['token']}")

    return getter


def storage_getter_from(areas):
    def getter(path):
        if path != "storage.json":
            raise AssertionError(f"path tak terduga: {path}")
        return {"storage": [{"Storage": {
            "Id": a["id"], "Path": a.get("path", ""), "Name": a["name"],
            "Type": a.get("type", "local"), "Scheme": a.get("scheme", "Medium"),
            "Enabled": a.get("enabled", True),
            "DoDelete": a.get("do_delete", True),
            "DiskTotalSpace": a["total_bytes"],
            "DiskUsedSpace": a["used_bytes"],
        }} for a in areas]}
    return getter


SAMPLE_AREAS = [
    {"id": 1, "name": "Default", "path": "/var/cache/zoneminder/events",
     "total_bytes": 155278983168, "used_bytes": 28625039360},
    {"id": 2, "name": "NewStorage",
     "path": "/var/cache/zoneminder/events/smb_recording",
     "total_bytes": 536870912000, "used_bytes": 0},
]


def fake_delete(path):
    DELETED.append(path)
    return 200


def seed():
    DB["Filters"]["rows"] = [{
        "Id": 1, "Name": "PurgeWhenFull", "UserId": 1, "ExecuteInterval": 60,
        "Query_json": ORIGINAL_QUERY, "AutoArchive": 0, "AutoUnarchive": 0,
        "AutoVideo": 0, "AutoUpload": 0, "AutoEmail": 0, "AutoMessage": 0,
        "AutoExecute": 0, "AutoDelete": 1, "AutoMove": 0, "AutoCopy": 0,
        "UpdateDiskSpace": 0, "Background": 1, "Concurrent": 0, "LockRows": 0,
    }]
    # Filter bawaan kedua ZM 1.38.6 (db/zm_create.sql.in): penghitung ulang
    # ukuran event. Dipakai halaman untuk menjelaskan tombol "Perbarui Data
    # Disk Space" -- ZM-lah yang menghitung ulang ukuran, bukan dashboard.
    DB["Filters"]["rows"].append({
        "Id": 2, "Name": "Update DiskSpace", "UserId": 1,
        "ExecuteInterval": 60,
        "Query_json": '{"terms":[{"attr":"DiskSpace","op":"IS","val":"NULL"},'
                      '{"cnj":"and","obr":"0","attr":"EndDateTime",'
                      '"op":"IS NOT","val":"NULL","cbr":"0"}]}',
        "AutoArchive": 0, "AutoUnarchive": 0, "AutoVideo": 0, "AutoUpload": 0,
        "AutoEmail": 0, "AutoMessage": 0, "AutoExecute": 0, "AutoDelete": 0,
        "AutoMove": 0, "AutoCopy": 0, "UpdateDiskSpace": 1, "Background": 1,
        "Concurrent": 0, "LockRows": 0,
    })
    DB["Storage"]["rows"] = [
        {"Id": 1, "Path": "/var/cache/zoneminder/events", "Name": "Default",
         "Type": "local", "DiskSpace": None, "Scheme": "Medium",
         "ServerId": 0, "DoDelete": 1, "Enabled": 1},
        {"Id": 2, "Path": "/var/cache/zoneminder/events/smb_recording",
         "Name": "NewStorage", "Type": "local", "DiskSpace": None,
         "Scheme": "Medium", "ServerId": None, "DoDelete": 1, "Enabled": 1},
    ]
    DB["Events"]["rows"] = [
        {"Id": 101, "MonitorId": 1, "StorageId": 2, "DiskSpace": 1000,
         "StartDateTime": "2026-01-01 00:00:00",
         "EndDateTime": "2026-01-01 00:01:00", "Archived": 0, "Locked": 0},
        {"Id": 102, "MonitorId": 1, "StorageId": 2, "DiskSpace": 2000,
         "StartDateTime": "2026-01-01 00:02:00",
         "EndDateTime": "2026-01-01 00:03:00", "Archived": 0, "Locked": 0},
        {"Id": 103, "MonitorId": 2, "StorageId": 1, "DiskSpace": 3000,
         "StartDateTime": "2026-01-01 00:04:00",
         "EndDateTime": "2026-01-01 00:05:00", "Archived": 0, "Locked": 0},
        {"Id": 104, "MonitorId": 2, "StorageId": 1, "DiskSpace": None,
         "StartDateTime": "2026-01-01 00:06:00",
         "EndDateTime": None, "Archived": 0, "Locked": 0},
        {"Id": 105, "MonitorId": 3, "StorageId": 1, "DiskSpace": 5000,
         "StartDateTime": "2026-01-01 00:07:00",
         "EndDateTime": "2026-01-01 00:08:00", "Archived": 1, "Locked": 0},
        {"Id": 106, "MonitorId": 3, "StorageId": 1, "DiskSpace": 7000,
         "StartDateTime": "2026-01-01 00:09:00",
         "EndDateTime": "2026-01-01 00:10:00", "Archived": 0, "Locked": 1},
    ]


def check(name, condition, detail=""):
    RESULTS.append((name, bool(condition), detail))
    mark = "OK   " if condition else "GAGAL"
    extra = "" if condition else "  -> " + str(detail)
    print(f"  [{mark}] {name}{extra}")


def main():
    print("=" * 66)
    print(" Verifikasi zm_purge.py (DB palsu skema asli + ZM API nyata)")
    print("=" * 66)

    install_fake_pymysql()
    seed()
    os.environ["ZM_DB_PASS"] = "dummy-for-harness"
    os.environ.setdefault("DASHBOARD_DATA_DIR", "/tmp/zm_purge_verify")

    import zm_purge

    zm_purge.DATA_DIR = pathlib.Path("/tmp/zm_purge_verify")
    zm_purge.CACHE_FILE = zm_purge.DATA_DIR / "storage_disk_cache.json"
    zm_purge.AUDIT_FILE = zm_purge.DATA_DIR / "purge_audit.jsonl"
    for stale in (zm_purge.CACHE_FILE, zm_purge.AUDIT_FILE):
        if stale.exists():
            stale.unlink()

    zm_purge._ZM["get"] = None
    zm_purge._ZM["delete"] = fake_delete

    print("\n[1] Self-check modul")
    zm_purge._selfcheck()
    check("_selfcheck() lulus", True)

    print("\n[2] Nama kolom Query terdeteksi dari skema")
    with zm_purge.db_connect() as conn, conn.cursor() as cursor:
        column = zm_purge._query_column(cursor)
    check("kolom Query = Query_json", column == "Query_json", column)

    print("\n[3] Baca filter PurgeWhenFull (baris asli ZM 1.38.6)")
    state = zm_purge.read_filter()
    check("free_percent 5 (used 95)", state["free_percent"] == 5.0,
          state["free_percent"])
    check("used_percent 95", state["used_percent"] == 95, state["used_percent"])
    check("execute_interval 60", state["execute_interval"] == 60)
    check("limit 100", state["limit"] == 100)
    check("auto_delete aktif", state["auto_delete"] is True)
    check("background aktif", state["background"] is True)
    check("pengaman hanya rekaman selesai", state["safety"]["only_finished"] is True)
    check("pengaman lewati arsip", state["safety"]["skip_archived"] is True)
    check("jumlah term tetap 3", len(state["query"]["terms"]) == 3,
          len(state["query"]["terms"]))

    print("\n[4] Simpan: sisa 15% -> terpakai 85")
    saved = zm_purge.save_filter({"free_storage_percent": 15,
                                  "execute_interval": 120, "limit": 25,
                                  "background": "1"})
    check("konversi free->used = 85", saved["used_percent"] == 85)
    stored = DB["Filters"]["rows"][0]
    query = zm_purge.parse_query(stored["Query_json"])
    check("Query_json menyimpan DiskPercent 85",
          zm_purge.find_term(query["terms"], "DiskPercent")["val"] == 85)
    check("limit tersimpan 25", query["limit"] == 25)
    check("ExecuteInterval tersimpan 120", stored["ExecuteInterval"] == 120)
    check("Background tersimpan 1", stored["Background"] == 1)
    check("term pengaman tetap utuh",
          zm_purge.safety_summary(query) == {"skip_archived": True,
                                             "only_finished": True})
    check("baca ulang memberi sisa 15%", zm_purge.read_filter()["free_percent"] == 15.0)

    print("\n[5] Toggle latar belakang")
    zm_purge.save_filter({"free_storage_percent": 15, "execute_interval": 120,
                          "limit": 25, "background": "0"})
    check("Background jadi 0", DB["Filters"]["rows"][0]["Background"] == 0)
    zm_purge.save_filter({"free_storage_percent": 15, "execute_interval": 120,
                          "limit": 25, "background": "1"})
    check("Background kembali 1", DB["Filters"]["rows"][0]["Background"] == 1)

    print("\n[6] Storage nyata dari ZoneMinder API")
    real_ok = True
    try:
        getter = make_real_get()
        zm_purge._ZM["get"] = getter
        storage = zm_purge.read_storage_areas()
        print("       " + json.dumps(
            [{"id": a["id"], "name": a["name"], "used%": a["used_percent"],
              "free%": a["free_percent"], "total": a["total_human"]}
             for a in storage.get("areas", [])], ensure_ascii=False))
    except Exception as exc:  # noqa: BLE001
        real_ok = False
        print(f"       (ZM API tidak terjangkau: {type(exc).__name__}: {exc})")
        storage = {"ok": False, "error": str(exc), "areas": []}
    if real_ok:
        names = [a["name"] for a in storage.get("areas", [])]
        check("storage.json terbaca", storage.get("ok") is True)
        check("ada >= 1 area", len(names) >= 1, names)
        check("Default ada", "Default" in names, names)
        check("persen 0..100",
              all(0 <= a["used_percent"] <= 100 for a in storage["areas"]))
        check("target = storage pertama", zm_purge.disk_target(
            storage["areas"])["name"] == names[0])
    else:
        check("storage.json terbaca", False, "server tidak terjangkau")

    zm_purge._ZM["get"] = storage_getter_from(SAMPLE_AREAS)
    fallback = zm_purge.read_storage_areas()
    check("fallback contoh: 2 area", len(fallback["areas"]) == 2)
    check("fallback: target = Default",
          zm_purge.disk_target(fallback["areas"])["name"] == "Default")
    check("fallback: StorageId 2 -> NewStorage",
          zm_purge.disk_target(fallback["areas"], 2)["name"] == "NewStorage")
    check("fallback: persen Default ~18.43",
          fallback["areas"][0]["used_percent"] == 18.43,
          fallback["areas"][0]["used_percent"])

    print("\n[7] Jalankan sekali: ditolak saat pemakaian < ambang")
    DELETED.clear()
    result = zm_purge.run_once(confirm=True)
    check("tidak ada yang dihapus", not DELETED, DELETED)
    check("alasan penolakan jelas", bool(result["skipped_reason"]),
          result["skipped_reason"])

    print("\n[8] Jalankan sekali: berjalan saat ambang terlampaui")
    zm_purge.save_filter({"free_storage_percent": 90, "execute_interval": 60,
                          "limit": 2, "background": "1"})
    DELETED.clear()
    result = zm_purge.run_once(confirm=True)
    check("ambang terpakai 10%", result["threshold_used_percent"] == 10,
          result["threshold_used_percent"])
    check("hanya 2 kandidat (limit)", result["matched"] == 2, result["matched"])
    check("2 rekaman dihapus", result["deleted"] == 2, result["deleted"])
    check("endpoint DELETE dipanggil 2x", len(DELETED) == 2, DELETED)
    check("pakai events/<id>.json",
          all(re.fullmatch(r"events/\d+\.json", p) for p in DELETED), DELETED)
    check("hanya selesai + belum arsip + tidak terkunci",
          DELETED == ["events/101.json", "events/102.json"], DELETED)
    check("ukuran dibebaskan 3000 byte", result["freed_bytes"] == 3000,
          result["freed_bytes"])
    check("tidak ada kegagalan", result["failed"] == 0, result["failed"])
    check("audit tercatat",
          zm_purge.AUDIT_FILE.is_file()
          and "run_once" in zm_purge.AUDIT_FILE.read_text(encoding="utf-8"))

    print("\n[9] Tolak penghapusan tanpa konfirmasi")
    try:
        zm_purge.run_once(confirm=False)
        check("tanpa confirm ditolak", False, "tidak melempar ValueError")
    except ValueError:
        check("tanpa confirm ditolak", True)

    print("\n[10] Perbarui data disk space")
    payload = zm_purge.update_disk_space()
    check("cache tertulis", zm_purge.CACHE_FILE.is_file())
    sizes = {row["Id"]: row["DiskSpace"] for row in DB["Storage"]["rows"]}
    check("Storage.DiskSpace terisi dari Events",
          sizes.get(1) == 15000 and sizes.get(2) == 3000, sizes)
    check("catatan rekaman tanpa ukuran muncul",
          any("belum punya ukuran" in note for note in payload["notes"]),
          payload["notes"])
    check("status filter Update DiskSpace terdeteksi",
          payload["updater"].get("found") is True
          and payload["updater"].get("background") is True,
          payload["updater"])
    check("catatan menyebut filter ZM yang menghitung ulang ukuran",
          any("Update DiskSpace" in note for note in payload["notes"]),
          payload["notes"])
    check("events_summary menghitung 6 rekaman",
          payload["events"]["count"] == 6, payload["events"]["count"])

    print("\n[11] Status gabungan untuk UI")
    data = zm_purge.status()
    check("db.available true", data["db"]["available"] is True,
          data["db"]["message"])
    check("filter terbaca", data["filter"] is not None, data.get("filter_error"))
    check("target terisi", data["target"] is not None)
    check("cache terkirim", data["cache"] is not None)
    check("audit terkirim", len(data["audit"]) >= 2, len(data["audit"]))
    check("batas nilai dikirim ke UI",
          data["limits"]["free_storage_percent"] == (1.0, 95.0))
    check("updater ikut di status()", data["updater"].get("found") is True,
          data["updater"])

    print("\n[12] Kegagalan DB tidak membuat halaman 500")
    zm_purge.DEFAULT_DB["password"] = ""
    zm_purge.DEFAULT_DB["password_file"] = "/tidak/ada"
    data = zm_purge.status()
    check("db.available false", data["db"]["available"] is False)
    check("pesan error informatif", "Password database" in data["db"]["message"],
          data["db"]["message"])
    check("storage tetap dilaporkan", data["storage"].get("ok") is True)

    print("\n[13] Registrasi route ke Flask (dengan Flask palsu)")
    routes, views = register_with_fake_flask(zm_purge)
    expected = {"/auto-purge", "/auto-purge.html", "/api/purge/status",
                "/api/purge/settings", "/api/purge/update-disk",
                "/api/purge/run-once"}
    check("semua route terdaftar", expected <= set(routes), sorted(routes))
    check("halaman memakai send_from_directory",
          views["auto_purge_page"]() == ("sent", "auto_purge.html"),
          views["auto_purge_page"]())
    check("settings menolak nilai di luar rentang",
          views["api_purge_settings"]()["status"] == 400,
          views["api_purge_settings"]())
    check("run-once menolak tanpa konfirmasi",
          views["api_purge_run_once"]()["status"] == 400,
          views["api_purge_run_once"]())
    status_body = views["api_purge_status"]()
    check("status mengembalikan dict JSON",
          isinstance(status_body, dict) and "storage" in status_body,
          type(status_body).__name__)

    print("\n" + "=" * 66)
    failed = [name for name, ok, _ in RESULTS if not ok]
    if failed:
        print(f" HASIL: {len(failed)} GAGAL dari {len(RESULTS)} pemeriksaan")
        for name in failed:
            print("   - " + name)
        return 1
    print(f" HASIL: SEMUA {len(RESULTS)} PEMERIKSAAN LULUS")
    return 0


def register_with_fake_flask(zm_purge):
    """Daftarkan route ke app Flask palsu untuk menguji WIRING, bukan rendering."""
    routes, views, registered = [], {}, {}

    class FakeApp:
        import_name = "__fake__"

        def route(self, rule, methods=None):
            def decorator(func):
                routes.append(rule)
                views[func.__name__] = func
                return func
            return decorator

    # Handler ZM yang dipakai view saat diuji.
    zm_purge._ZM["get"] = storage_getter_from(SAMPLE_AREAS)
    zm_purge._ZM["delete"] = fake_delete

    fake = types.ModuleType("flask")

    def jsonify(payload):
        return payload

    def send_from_directory(directory, filename):
        return ("sent", filename)

    class FakeRequest:
        def __init__(self, body=None):
            self._body = body

        def get_json(self, silent=False):
            return self._body

    fake.jsonify = jsonify
    fake.send_from_directory = send_from_directory
    fake.request = FakeRequest()
    sys.modules["flask"] = fake

    # app.py menyediakan zm_api_get/zm_delete; tiru modul app-nya.
    app_module = types.ModuleType("__fake__")
    app_module.zm_api_get = storage_getter_from(SAMPLE_AREAS)
    app_module.zm_delete = fake_delete
    sys.modules["__fake__"] = app_module

    zm_purge.register_auto_purge(FakeApp())

    # Bungkus view agar mudah diperiksa: (payload, status).
    def wrap_single(view):
        def inner():
            result = view()
            if isinstance(result, tuple):
                return {"status": result[1], "body": result[0]}
            return result
        return inner

    for name in ("api_purge_status",):
        views[name] = wrap_single(views[name])

    fake.request = FakeRequest({"free_storage_percent": 900,
                                 "execute_interval": 60, "limit": 100})
    settings_view = views["api_purge_settings"]
    views["api_purge_settings"] = lambda: {"status": settings_view()[1]}

    fake.request = FakeRequest({"confirm": "bukan-delete"})
    run_view = views["api_purge_run_once"]
    views["api_purge_run_once"] = lambda: {"status": run_view()[1]}

    return routes, views


if __name__ == "__main__":
    sys.exit(main())
