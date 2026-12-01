#!/usr/bin/env python3
"""Verifikasi zm_filters.py tanpa Docker, tanpa Flask, tanpa PyMySQL.

Pola sama dengan _verify_zm_purge.py: modul `pymysql` palsu disuntik ke
sys.modules dengan tabel Filters/Events/Storage/Logs berskema ASLI ZM 1.38.6
(db/zm_create.sql.in), lalu setiap perilaku penting diperiksa.

Yang diuji di sini (dan tidak diuji oleh _verify_zm_purge.py):
  1. apply_storage_scope()  -- term StorageId ditambah/dihapus dengan benar
  2. build_where()          -- term filter diterjemahkan ke SQL, term asing
                               dilaporkan (bukan diam-diam diabaikan)
  3. preview_query()        -- count/ukuran/rentang + batas `limit`
  4. build_template()       -- template cepat selalu membawa term pengaman
  5. save_filter_settings() -- simpan cakupan storage tanpa merusak term lain
  6. build_rule()/save_rule()/rule_from_filter() -- form aturan purge ramah
                               operator (sisa free space + retensi hari),
                               termasuk penolakan isian berbahaya
  7. refresh_retention()    -- tanggal potong retensi tidak pernah basi
  8. run_rule_once()        -- eksekusi aturan mana pun lewat Event::delete()
  9. registrasi route Flask palsu

Jalankan dari root repo:
    python3 html_dashboard/_verify_zm_filters.py
"""
from __future__ import annotations

import datetime
import os
import pathlib
import sys
import types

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

DB = {"Filters": {"rows": []}, "Events": {"rows": []},
      "Storage": {"rows": []}, "Logs": {"rows": []}}

ORIGINAL_QUERY = (
    '{"sort_field":"Id","terms":[{"val":0,"attr":"Archived","op":"="},'
    '{"cnj":"and","val":95,"attr":"DiskPercent","op":">="},'
    '{"cnj":"and","obr":"0","attr":"EndDateTime","op":"IS NOT",'
    '"val":"NULL","cbr":"0"}],"limit":100,"sort_asc":1}'
)

RESULTS = []
DELETED = []
SAMPLE_AREAS = [
    {"id": 1, "name": "Default", "path": "/var/cache/zoneminder/events",
     "total_bytes": 155278983168, "used_bytes": 28625039360},
    {"id": 2, "name": "NewStorage",
     "path": "/var/cache/zoneminder/events/smb_recording",
     "total_bytes": 536870912000, "used_bytes": 0},
]


class FakeCursor:
    """Cursor palsu yang mengevaluasi WHERE hasil build_where() pada baris
    Events palsu. Bila modul menghasilkan syarat yang tidak dikenali, uji
    GAGAL (bukan lulus diam-diam)."""

    def __init__(self, store):
        self.store = store
        self.result = []
        self.sql = ""
        self.lastrowid = None

    def _events(self, sql, params=()):
        """Terapkan syarat WHERE pada baris Events palsu.

        Parameter `%s` diambil berurutan dari `params`, sama seperti driver
        MySQL. Bila modul menghasilkan syarat yang tidak dikenali, uji GAGAL
        (tidak boleh lulus diam-diam).
        """
        picked = []
        for row in self.store["Events"]["rows"]:
            values = list(params)  # parameter dipakai ulang untuk TIAP baris
            ok = True
            for chunk in sql.split(" AND "):
                chunk = chunk.strip()
                if chunk in ("", "1=1"):
                    continue
                field = None
                if "`" in chunk:
                    field = chunk.split("`")[1]
                needs_param = "%s" in chunk
                if needs_param:
                    value = values.pop(0) if values else None
                else:
                    # Syarat literal (mis. `Locked` = 0): ambil angka terakhir.
                    tail = chunk.split("=")[-1].strip().strip("'")
                    try:
                        value = int(tail)
                    except ValueError:
                        value = None

                if field == "Archived":
                    if int(row.get("Archived") or 0) != int(value):
                        ok = False
                elif field == "Locked":
                    if "<>" in chunk:
                        if int(row.get("Locked") or 0) == 0:
                            ok = False
                    elif int(row.get("Locked") or 0) != int(value):
                        ok = False
                elif field == "StorageId":
                    if row.get("StorageId") is None or \
                            int(row["StorageId"]) != int(value):
                        ok = False
                elif field == "MonitorId":
                    if row.get("MonitorId") is None or \
                            int(row["MonitorId"]) != int(value):
                        ok = False
                elif field == "EndDateTime":
                    if "IS NOT NULL" in chunk:
                        if not row.get("EndDateTime"):
                            ok = False
                    elif "IS NULL" in chunk:
                        if row.get("EndDateTime"):
                            ok = False
                    else:
                        raise AssertionError("syarat EndDateTime tak dikenal: " + chunk)
                elif field == "StartDateTime":
                    if "IS NULL" in chunk:
                        if row.get("StartDateTime"):
                            ok = False
                    elif row.get("StartDateTime") is None or \
                            str(row["StartDateTime"]) >= str(value):
                        ok = False
                elif field == "DiskSpace":
                    if "IS NULL" in chunk:
                        if row.get("DiskSpace") is not None:
                            ok = False
                    else:
                        raise AssertionError("syarat DiskSpace tak dikenal: " + chunk)
                elif field == "Name":
                    if str(value).strip("%") not in str(row.get("Name") or ""):
                        ok = False
                else:
                    raise AssertionError("syarat SQL tak dikenal harness: " + chunk)
            if ok:
                picked.append(row)
        return picked

    def execute(self, sql, params=None):
        params = tuple(params or ())
        flat = " ".join(sql.split())
        self.sql = flat

        if "information_schema.COLUMNS" in flat:
            cols = FILTER_COLS if params[0] == "Filters" else STORAGE_COLS
            self.result = [{"c": c} for c in sorted(cols)]
            return

        if flat.startswith("SELECT Id, Name, Background, AutoDelete, ExecuteInterval"):
            rows = [{"Id": r["Id"], "Name": r["Name"],
                     "Background": r["Background"],
                     "AutoDelete": r["AutoDelete"],
                     "ExecuteInterval": r["ExecuteInterval"],
                     "UpdateDiskSpace": r["UpdateDiskSpace"],
                     "QueryJson": r["Query_json"]}
                    for r in self.store["Filters"]["rows"]]
            if params:
                rows = [r for r in rows if r["Id"] == params[0]][:1]
            self.result = rows
            return

        # Bentuk query milik zm_purge.read_filter() (dipakai run_filter_proxy).
        if flat.startswith("SELECT Id, Name, Background, AutoDelete, Concurrent"):
            self.result = [{"Id": r["Id"], "Name": r["Name"],
                            "Background": r["Background"],
                            "AutoDelete": r["AutoDelete"],
                            "Concurrent": r["Concurrent"],
                            "ExecuteInterval": r["ExecuteInterval"],
                            "QueryJson": r["Query_json"]}
                           for r in self.store["Filters"]["rows"]
                           if r["Name"] == params[0]][:1]
            return

        if flat.startswith("SELECT Id, Name, Background, ExecuteInterval"):
            self.result = [{"Id": r["Id"], "Name": r["Name"],
                            "Background": r["Background"],
                            "ExecuteInterval": r["ExecuteInterval"],
                            "AutoDelete": r["AutoDelete"]}
                           for r in self.store["Filters"]["rows"]
                           if r["Name"] == params[0]][:1]
            return

        # --- pembuat aturan purge (form ramah operator) -------------------
        if flat.startswith("INSERT INTO Filters"):
            name, user_id, query_json, background, interval = params
            row_id = max([r["Id"] for r in self.store["Filters"]["rows"]] + [0]) + 1
            self.store["Filters"]["rows"].append({
                "Id": row_id, "Name": name, "UserId": user_id,
                "ExecuteInterval": interval, "Query_json": query_json,
                "AutoArchive": 0, "AutoUnarchive": 0, "AutoVideo": 0,
                "AutoUpload": 0, "AutoEmail": 0, "AutoMessage": 0,
                "AutoExecute": 0, "AutoDelete": 1, "AutoMove": 0, "AutoCopy": 0,
                "UpdateDiskSpace": 0, "Background": background,
                "Concurrent": 0, "LockRows": 0,
            })
            self.lastrowid = row_id
            self.result = []
            return

        if flat.startswith("UPDATE Filters SET Name="):
            name, query_json, background, interval, row_id = params
            for row in self.store["Filters"]["rows"]:
                if row["Id"] == row_id:
                    row["Name"] = name
                    row["Query_json"] = query_json
                    row["Background"] = background
                    row["ExecuteInterval"] = interval
                    row["AutoDelete"] = 1
            self.result = []
            return

        if flat.startswith("DELETE FROM Filters WHERE Id="):
            row_id = params[0]
            self.store["Filters"]["rows"] = [
                r for r in self.store["Filters"]["rows"] if r["Id"] != row_id]
            self.result = []
            return

        if flat.startswith("UPDATE Filters SET") and "ExecuteInterval" in flat:
            query_json, interval, background, row_id = params
            for row in self.store["Filters"]["rows"]:
                if row["Id"] == row_id:
                    row["Query_json"] = query_json
                    row["ExecuteInterval"] = interval
                    row["Background"] = background
            self.result = []
            return

        if flat.startswith("UPDATE Filters SET"):
            query_json, row_id = params
            for row in self.store["Filters"]["rows"]:
                if row["Id"] == row_id:
                    row["Query_json"] = query_json
            self.result = []
            return

        if "FROM Logs WHERE Component IN" in flat:
            name_filter = None
            if "Message LIKE" in flat:
                name_filter = str(params[-2]).strip("%")
            limit = int(params[-1])
            rows = list(self.store["Logs"]["rows"])
            if name_filter:
                rows = [r for r in rows if name_filter in r["Message"]]
            rows.sort(key=lambda r: r["Id"], reverse=True)
            self.result = rows[:limit]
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

        if flat.startswith("SELECT E.Id, E.MonitorId, COALESCE(E.DiskSpace,0)"):
            where = flat.split("FROM Events E WHERE ")[1]
            where = where.split(" ORDER BY")[0]
            limit = int(params[-1])
            rows = self._events(where, params[:-1])[:limit]
            self.result = [{"Id": r["Id"], "MonitorId": r["MonitorId"],
                            "DiskSpace": r.get("DiskSpace") or 0,
                            "StartDateTime": r.get("StartDateTime"),
                            "EndDateTime": r.get("EndDateTime")}
                           for r in rows]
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

        if flat.startswith("SELECT COUNT(*) AS n, COALESCE(SUM(E.DiskSpace),0) AS bytes,"):
            where = flat.split("FROM Events E WHERE ")[1]
            where = where.split(" ORDER BY")[0]
            rows = self._events(where, params)
            starts = [r.get("StartDateTime") for r in rows if r.get("StartDateTime")]
            self.result = [{
                "n": len(rows),
                "bytes": sum(int(r.get("DiskSpace") or 0) for r in rows),
                "first_at": min(starts) if starts else None,
                "last_at": max(starts) if starts else None,
                "unknown_size": sum(1 for r in rows if r.get("DiskSpace") is None),
            }]
            return

        if flat.startswith("SELECT COUNT(*) AS n, COALESCE(SUM(t.DiskSpace),0) AS bytes"):
            where = flat.split("FROM Events E WHERE ")[1]
            where = where.split(" ORDER BY E.`Id` ASC LIMIT")[0]
            limit = int(params[-1])
            rows = self._events(where, params[:-1])[:limit]
            self.result = [{"n": len(rows),
                            "bytes": sum(int(r.get("DiskSpace") or 0)
                                         for r in rows)}]
            return

        if flat.startswith("SELECT COUNT(*) AS n"):
            where = flat.split("FROM Events E WHERE ", 1)[1]
            rows = self._events(where, params)
            self.result = [{"n": len(rows)}]
            return

        raise AssertionError("SQL tak dikenal harness: " + flat[:140])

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

    def cursor(self):
        return FakeCursor(self.store)

    def commit(self):
        pass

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


def storage_getter(path):
    if path != "storage.json":
        raise AssertionError("path tak terduga: " + path)
    return {"storage": [{"Storage": {
        "Id": a["id"], "Path": a["path"], "Name": a["name"], "Type": "local",
        "Scheme": "Medium", "Enabled": True, "DoDelete": True,
        "DiskTotalSpace": a["total_bytes"], "DiskUsedSpace": a["used_bytes"],
    }} for a in SAMPLE_AREAS]}


def fake_delete(path):
    DELETED.append(path)
    return 200


def seed():
    DB["Filters"]["rows"] = [
        {"Id": 1, "Name": "PurgeWhenFull", "UserId": 1, "ExecuteInterval": 60,
         "Query_json": ORIGINAL_QUERY, "AutoArchive": 0, "AutoUnarchive": 0,
         "AutoVideo": 0, "AutoUpload": 0, "AutoEmail": 0, "AutoMessage": 0,
         "AutoExecute": 0, "AutoDelete": 1, "AutoMove": 0, "AutoCopy": 0,
         "UpdateDiskSpace": 0, "Background": 1, "Concurrent": 0, "LockRows": 0},
        {"Id": 2, "Name": "Update DiskSpace", "UserId": 1, "ExecuteInterval": 60,
         "Query_json": '{"terms":[{"attr":"DiskSpace","op":"IS","val":"NULL"}]}',
         "AutoArchive": 0, "AutoUnarchive": 0, "AutoVideo": 0, "AutoUpload": 0,
         "AutoEmail": 0, "AutoMessage": 0, "AutoExecute": 0, "AutoDelete": 0,
         "AutoMove": 0, "AutoCopy": 0, "UpdateDiskSpace": 1, "Background": 1,
         "Concurrent": 0, "LockRows": 0},
    ]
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
         "StartDateTime": "2026-01-02 00:04:00",
         "EndDateTime": "2026-01-02 00:05:00", "Archived": 0, "Locked": 0},
        {"Id": 104, "MonitorId": 2, "StorageId": 1, "DiskSpace": None,
         "StartDateTime": "2026-01-02 00:06:00",
         "EndDateTime": None, "Archived": 0, "Locked": 0},
        {"Id": 105, "MonitorId": 3, "StorageId": 1, "DiskSpace": 5000,
         "StartDateTime": "2026-01-03 00:07:00",
         "EndDateTime": "2026-01-03 00:08:00", "Archived": 1, "Locked": 0},
        {"Id": 106, "MonitorId": 3, "StorageId": 1, "DiskSpace": 7000,
         "StartDateTime": "2026-01-03 00:09:00",
         "EndDateTime": "2026-01-03 00:10:00", "Archived": 0, "Locked": 1},
    ]
    DB["Logs"]["rows"] = [
        {"Id": 11, "TimeKey": "1767225600.0", "Component": "zmfilter",
         "Level": 0, "Code": "INF", "Message": "Running filter PurgeWhenFull",
         "File": "zmfilter.pl", "Line": 200},
        {"Id": 12, "TimeKey": "1767225601.0", "Component": "zmfilter",
         "Level": 3, "Code": "ERR", "Message": "PurgeWhenFull: delete failed",
         "File": "zmfilter.pl", "Line": 240},
        {"Id": 13, "TimeKey": "1767225602.0", "Component": "web_php",
         "Level": 0, "Code": "INF", "Message": "Unrelated line",
         "File": "index.php", "Line": 10},
    ]


def check(name, condition, detail=""):
    RESULTS.append((name, bool(condition), detail))
    mark = "OK   " if condition else "GAGAL"
    print(f"  [{mark}] {name}" + ("" if condition else f"  -> {detail}"))


# ============================================================================
# FLASK PALSU (menguji WIRING route, bukan rendering)
# ============================================================================
def register_with_fake_flask(zf):
    routes, views = [], {}

    class FakeApp:
        import_name = "__fake__"

        def route(self, rule, methods=None, endpoint=None):
            def decorator(func):
                routes.append(rule)
                views[func.__name__] = func
                return func
            return decorator

    fake = types.ModuleType("flask")

    def jsonify(payload):
        return payload

    def send_from_directory(directory, filename):
        return ("sent", filename)

    class FakeRequest:
        def __init__(self, body=None, args=None):
            self._body = body or {}
            self.args = args or {}

        def get_json(self, silent=False):
            return self._body

    fake.jsonify = jsonify
    fake.send_from_directory = send_from_directory
    fake.request = FakeRequest()
    sys.modules["flask"] = fake

    app_module = types.ModuleType("__fake__")
    app_module.zm_api_get = storage_getter
    app_module.zm_delete = fake_delete
    sys.modules["__fake__"] = app_module

    zf.register_filter_routes(FakeApp())
    return routes, views, fake


def set_request(fake, body=None, args=None):
    """Ubah isi request yang SUDAH diimpor zm_filters.

    Modul memakai `from flask import request`, sehingga nama `request` di
    dalamnya terikat ke objek yang sama dengan `fake.request` saat registrasi.
    Mengganti fake.request dengan objek baru tidak akan terlihat oleh modul;
    karena itu objek lamanya dimutasi, bukan diganti.
    """
    fake.request._body = body or {}
    fake.request.args = args or {}


def unwrap(view):
    result = view()
    if isinstance(result, tuple):
        return {"status": result[1], "body": result[0]}
    return {"status": 200, "body": result}


def main():
    print("=" * 68)
    print(" Verifikasi zm_filters.py (DB palsu skema asli ZM 1.38.6)")
    print("=" * 68)

    install_fake_pymysql()
    seed()
    os.environ["ZM_DB_PASS"] = "dummy-for-harness"
    os.environ.setdefault("DASHBOARD_DATA_DIR", "/tmp/zm_filters_verify")

    import zm_purge
    import zm_filters as zf

    zm_purge.DATA_DIR = pathlib.Path("/tmp/zm_filters_verify")
    zm_purge.AUDIT_FILE = zm_purge.DATA_DIR / "purge_audit.jsonl"
    zm_purge.CACHE_FILE = zm_purge.DATA_DIR / "storage_disk_cache.json"
    zm_purge._ZM["get"] = storage_getter
    zm_purge._ZM["delete"] = fake_delete

    print("\n[1] Cakupan storage: satu storage vs seluruh storage")
    terms = [{"val": 0, "attr": "Archived", "op": "="},
             {"cnj": "and", "val": 85, "attr": "DiskPercent", "op": ">="}]
    zf.apply_storage_scope(terms, 2)
    stored = zf.find_term(terms, "StorageId")
    check("term StorageId ditambahkan", stored is not None, terms)
    check("nilai StorageId = 2", stored and int(stored["val"]) == 2, stored)
    check("operator '='", stored and stored["op"] == "=", stored)
    check("diletakkan sebelum DiskPercent",
          [t.get("attr") for t in terms] == ["Archived", "StorageId", "DiskPercent"],
          [t.get("attr") for t in terms])
    check("term lain tidak berubah",
          zf.find_term(terms, "Archived")["val"] == 0
          and zf.find_term(terms, "DiskPercent")["val"] == 85)

    zf.apply_storage_scope(terms, 1)
    check("ganti storage tidak menggandakan term",
          len([t for t in terms if t.get("attr") == "StorageId"]) == 1, terms)
    check("nilai jadi 1", int(zf.find_term(terms, "StorageId")["val"]) == 1)

    zf.apply_storage_scope(terms, None)
    check("mode seluruh storage MENGHAPUS term StorageId",
          zf.find_term(terms, "StorageId") is None, terms)
    check("jumlah term kembali 2", len(terms) == 2, terms)

    check("normalize 'all' -> None", zf.normalize_storage_scope("all") is None)
    check("normalize '' -> None", zf.normalize_storage_scope("") is None)
    check("normalize '2' -> 2", zf.normalize_storage_scope("2") == 2)
    try:
        zf.normalize_storage_scope("storage-baru")
        check("nilai tak dikenal ditolak", False, "tidak melempar ValueError")
    except ValueError:
        check("nilai tak dikenal ditolak", True)

    print("\n[2] Baca daftar filter")
    listing = zf.list_filters()
    check("2 filter terbaca", listing["count"] == 2, listing["count"])
    first = listing["filters"][0]
    check("PurgeWhenFull terdeteksi menghapus",
          first["name"] == "PurgeWhenFull" and first["deletes_events"] is True,
          first["name"])
    check("ambang 95 terbaca", first["used_percent"] == 95, first["used_percent"])
    check("tanpa StorageId -> scope 'all'", first["storage_scope"] == "all",
          first["storage_scope"])
    check("term_count = 3", first["term_count"] == 3, first["term_count"])

    print("\n[3] Bangun WHERE dari term")
    state = zf.read_filter_by_id(1)
    sql, params = zf.build_where(state["query"], None)
    check("mode seluruh storage: tanpa syarat StorageId", "StorageId" not in sql, sql)
    check("DiskPercent tidak diterjemahkan ke SQL", "DiskPercent" not in sql, sql)
    check("syarat Archived ikut", "`Archived`" in sql, sql)
    check("syarat EndDateTime IS NOT NULL ikut", "IS NOT NULL" in sql, sql)

    sql2, params2 = zf.build_where(state["query"], 2)
    check("mode storage tunggal: syarat StorageId ada", "StorageId" in sql2, sql2)
    check("parameter StorageId = 2", 2 in params2, params2)

    ignored = []
    tricky = {"terms": [{"attr": "Notes", "op": "LIKE", "val": "%x%"},
                        {"attr": "Archived", "op": "=", "val": 0}]}
    sql3, _ = zf.build_where(tricky, None, ignored)
    check("term tak didukung dilaporkan", ignored == ["Notes"], ignored)
    check("term lain tetap diterjemahkan", "`Archived`" in sql3, sql3)

    print("\n[4] Pratinjau target (tanpa menghapus)")
    DELETED.clear()
    preview = zf.preview_query(state["query"], None)
    check("tidak ada penghapusan saat pratinjau", not DELETED, DELETED)
    check("seluruh storage: 3 rekaman cocok", preview["matched"] == 3,
          preview["matched"])
    check("total ukuran 6000 byte", preview["matched_bytes"] == 6000,
          preview["matched_bytes"])
    check("will_delete = 3", preview["will_delete"] == 3, preview["will_delete"])
    check("rentang waktu terisi",
          str(preview["first_event"]).startswith("2026-01-01")
          and str(preview["last_event"]).startswith("2026-01-02"),
          (preview["first_event"], preview["last_event"]))
    check("rekaman belum selesai dihitung terlindungi",
          preview["guard"]["unfinished"] == 1, preview["guard"])
    # Event 104 (belum selesai) juga belum punya DiskSpace. Karena syarat
    # EndDateTime sudah mengecualikannya, ia TIDAK boleh ikut terhitung di
    # himpunan "cocok" — tetapi harus muncul di angka pengaman.
    check("tidak ada rekaman cocok yang tanpa ukuran",
          preview["unknown_size"] == 0, preview["unknown_size"])
    check("rekaman tanpa ukuran dilaporkan di pengaman",
          preview["guard"]["missing_size"] == 1, preview["guard"])
    check("cakupan dilaporkan 'all'", preview["scope"] == "all", preview["scope"])

    preview2 = zf.preview_query(state["query"], 2)
    check("NewStorage: 2 rekaman cocok", preview2["matched"] == 2,
          preview2["matched"])
    check("NewStorage: 3000 byte", preview2["matched_bytes"] == 3000,
          preview2["matched_bytes"])

    preview3 = zf.preview_query(state["query"], 1)
    check("Default: 1 rekaman cocok", preview3["matched"] == 1,
          preview3["matched"])
    check("cakupan dilaporkan 1", preview3["scope"] == 1, preview3["scope"])

    preview4 = zf.preview_query(state["query"], None, limit=2)
    check("limit 2 -> akan hapus 2", preview4["will_delete"] == 2,
          preview4["will_delete"])
    check("sisa di luar limit dilaporkan", preview4["history_hole"] == 1,
          preview4["history_hole"])

    print("\n[5] Template cepat")
    catalog = zf.template_catalog()
    ids = [t["id"] for t in catalog]
    check("katalog >= 4 template", len(catalog) >= 4, len(catalog))
    check("template 'Jaga Sisa 15%' ada", "keep_free" in ids, ids)
    check("template retensi hari ada", "retention_days" in ids, ids)
    check("template seluruh storage ada", "purge_all" in ids, ids)

    built = zf.build_template("keep_free", 2)
    check("keep_free -> 85% terpakai", built["used_percent"] == 85,
          built["used_percent"])
    check("keep_free -> sisa 15%", built["free_percent"] == 15.0,
          built["free_percent"])
    tterms = built["query"]["terms"]
    check("template membawa pengaman Archived",
          zf.find_term(tterms, "Archived") is not None)
    check("template membawa pengaman EndDateTime",
          zf.find_term(tterms, "EndDateTime") is not None)
    check("template membawa pengaman Locked",
          zf.find_term(tterms, "Locked") is not None)
    check("StorageId 2 diterapkan",
          int(zf.find_term(tterms, "StorageId")["val"]) == 2, tterms)

    built_all = zf.build_template("purge_all", 2)
    check("purge_all mengabaikan pilihan storage -> tanpa StorageId",
          zf.find_term(built_all["query"]["terms"], "StorageId") is None,
          built_all["query"]["terms"])

    built_days = zf.build_template("retention_days", None, days=30)
    cut = zf.find_term(built_days["query"]["terms"], "StartDateTime")
    check("retensi hari memakai StartDateTime <",
          cut is not None and cut["op"] == "<", cut)
    check("retensi hari tanpa ambang DiskPercent",
          zf.find_term(built_days["query"]["terms"], "DiskPercent") is None,
          built_days["query"]["terms"])
    check("retensi 30 hari -> days=30", built_days["days"] == 30, built_days["days"])

    rejected = 0
    for bad in ({"template": "tidak-ada"},
                {"template": "retention_days"},
                {"template": "retention_days", "days": 0},
                {"template": "retention_days", "days": "abc"}):
        try:
            zf.build_template(bad.get("template"), None, bad.get("days"),
                              bad.get("used_percent"))
        except ValueError:
            rejected += 1
    check("4 konfigurasi template tidak sah ditolak", rejected == 4, rejected)

    print("\n[6] Template diuji lewat pratinjau")
    prev = zf.preview_query(built["query"], built["storage_id"])
    check("keep_free/NewStorage mencocokkan 2 rekaman", prev["matched"] == 2,
          prev["matched"])
    prev_days = zf.preview_query(built_days["query"], None)
    check("retensi tetap melindungi rekaman belum selesai",
          prev_days["guard"]["unfinished"] == 1, prev_days["guard"])

    print("\n[7] Simpan pengaturan (cakupan storage)")
    DB["Filters"]["rows"][0]["Query_json"] = ORIGINAL_QUERY
    saved = zf.save_filter_settings({"filter_id": 1, "storage_scope": 2,
                                     "execute_interval": 120, "limit": 25,
                                     "background": "0"})
    check("storage tersimpan = 2", saved["filter"]["storage_id"] == 2,
          saved["filter"]["storage_id"])
    stored_query = zf.parse_query(DB["Filters"]["rows"][0]["Query_json"])
    check("term StorageId masuk Query_json",
          int(zf.find_term(stored_query["terms"], "StorageId")["val"]) == 2,
          stored_query["terms"])
    check("limit tersimpan 25", stored_query["limit"] == 25, stored_query["limit"])
    check("ExecuteInterval tersimpan 120",
          DB["Filters"]["rows"][0]["ExecuteInterval"] == 120)
    check("Background tersimpan 0", DB["Filters"]["rows"][0]["Background"] == 0)
    check("term pengaman tetap utuh",
          zf.safety_summary(stored_query) == {"skip_archived": True,
                                              "only_finished": True},
          zf.safety_summary(stored_query))
    check("ambang DiskPercent tidak berubah", saved["filter"]["used_percent"] == 95,
          saved["filter"]["used_percent"])

    zf.save_filter_settings({"filter_id": 1, "storage_scope": "all"})
    stored_query = zf.parse_query(DB["Filters"]["rows"][0]["Query_json"])
    check("mode seluruh storage menghapus term StorageId",
          zf.find_term(stored_query["terms"], "StorageId") is None,
          stored_query["terms"])
    check("jumlah term kembali 3", len(stored_query["terms"]) == 3,
          len(stored_query["terms"]))

    zf.save_filter_settings({"filter_id": 1, "used_percent": 70})
    stored_query = zf.parse_query(DB["Filters"]["rows"][0]["Query_json"])
    check("ambang diubah ke 70",
          int(zf.find_term(stored_query["terms"], "DiskPercent")["val"]) == 70,
          stored_query["terms"])

    try:
        zf.save_filter_settings({"filter_id": 1})
        check("payload kosong ditolak", False, "tidak melempar ValueError")
    except ValueError:
        check("payload kosong ditolak", True)
    try:
        zf.save_filter_settings({"filter_id": 999, "limit": 10})
        check("filter tidak ada -> LookupError", False, "tidak melempar")
    except LookupError:
        check("filter tidak ada -> LookupError", True)

    print("\n[8] Terapkan template ke filter")
    DB["Filters"]["rows"][0]["Query_json"] = ORIGINAL_QUERY
    applied = zf.apply_template({"filter_id": 1, "template": "keep_free",
                                 "storage_scope": 1})
    check("template terpasang", applied["ok"] is True, applied)
    fresh = zf.parse_query(DB["Filters"]["rows"][0]["Query_json"])
    check("ambang hasil template 85",
          int(zf.find_term(fresh["terms"], "DiskPercent")["val"]) == 85,
          fresh["terms"])
    check("StorageId 1 terpasang",
          int(zf.find_term(fresh["terms"], "StorageId")["val"]) == 1, fresh["terms"])

    print("\n[9] Log eksekusi terakhir")
    logs = zf.read_filter_logs(10, "PurgeWhenFull")
    check("log terbaca", logs["ok"] is True, logs.get("error"))
    check("hanya baris yang menyebut filter", logs["count"] == 2, logs["count"])
    check("komponen zmfilter",
          all(r["component"] == "zmfilter" for r in logs["rows"]),
          [r["component"] for r in logs["rows"]])
    check("waktu terformat ISO", logs["rows"][0]["at"].startswith("20"),
          logs["rows"][0]["at"])
    check("baris error ikut terbaca",
          any(r["level"] == 3 for r in logs["rows"]),
          [r["level"] for r in logs["rows"]])

    print("\n[10] Status gabungan untuk halaman")
    data = zf.status()
    check("db.available true", data["db"]["available"] is True,
          data["db"]["message"])
    check("storage ok", data["storage"].get("ok") is True,
          data["storage"].get("error"))
    check("daftar filter terisi", len(data["filters"]) == 2, len(data["filters"]))
    check("filter default = PurgeWhenFull",
          data["filter"] and data["filter"]["name"] == "PurgeWhenFull",
          data["filter"] and data["filter"]["name"])
    check("scope_label terisi", bool(data["filter"]["scope_label"]),
          data["filter"].get("scope_label"))
    check("measured_storage terisi", data["filter"]["measured_storage"] is not None)
    check("katalog template dikirim", len(data["templates"]) >= 4)
    check("log ikut dikirim", data["logs"].get("ok") is True)
    scoped = zf.status(1)
    check("filter_id dihormati", scoped["filter"]["id"] == 1, scoped["filter"]["id"])

    print("\n[11] Kegagalan DB tidak membuat halaman 500")
    zm_purge.DEFAULT_DB["password"] = ""
    zm_purge.DEFAULT_DB["password_file"] = "/tidak/ada"
    broken = zf.status()
    check("db.available false", broken["db"]["available"] is False)
    check("pesan tetap informatif", "Password database" in broken["db"]["message"],
          broken["db"]["message"])
    check("tidak melempar exception", isinstance(broken, dict))
    zm_purge.DEFAULT_DB["password"] = "dummy-for-harness"

    print("\n[12] Registrasi route Flask")
    routes, views, fake = register_with_fake_flask(zf)
    expected = {"/filter", "/filter.html", "/api/filters/list",
                "/api/filters/status", "/api/filters/preview",
                "/api/filters/save", "/api/filters/template",
                "/api/filters/run-once", "/api/filters/update-disk",
                "/api/filters/logs", "/api/filters/rule",
                "/api/filters/rule/save", "/api/filters/rule/delete",
                "/api/filters/rule/preview", "/api/filters/rule/refresh"}
    check("semua route terdaftar", expected <= set(routes), sorted(routes))
    page_view = views.get("filter_page") or views.get("_page")
    check("halaman dilayani dari disk",
          page_view() == ("sent", "filters.html"), page_view())

    set_request(fake, {})
    check("preview tanpa filter_id/template -> 400",
          unwrap(views["api_filters_preview"])["status"] == 400,
          unwrap(views["api_filters_preview"]))

    set_request(fake, {"filter_id": 1, "storage_scope": "all"})
    body = unwrap(views["api_filters_preview"])
    check("preview filter_id=1 -> 200", body["status"] == 200, body)
    check("preview mengirim matched", "matched" in body["body"], body["body"])
    check("preview mengirim label cakupan",
          str(body["body"]["storage_scope_label"]).startswith("Seluruh Storage"),
          body["body"]["storage_scope_label"])

    set_request(fake, {"filter_id": 1, "template": "keep_free_10",
                       "storage_scope": 2})
    tbody = unwrap(views["api_filters_preview"])
    check("preview template -> 200", tbody["status"] == 200, tbody)
    check("preview template menghitung 2 rekaman NewStorage",
          tbody["body"]["matched"] == 2, tbody["body"])

    set_request(fake, {"filter_id": 1})
    check("run-once tanpa konfirmasi -> 400",
          unwrap(views["api_filters_run_once"])["status"] == 400,
          unwrap(views["api_filters_run_once"]))

    set_request(fake, {"filter_id": 999, "storage_scope": "all"})
    check("preview filter tidak ada -> 404",
          unwrap(views["api_filters_preview"])["status"] == 404,
          unwrap(views["api_filters_preview"]))

    set_request(fake, {}, {"limit": "5"})
    lbody = unwrap(views["api_filters_logs"])
    check("logs -> 200", lbody["status"] == 200, lbody)
    check("logs mengembalikan baris", lbody["body"].get("ok") is True)

    print("\n[13] Jalankan sekali: hanya PurgeWhenFull yang dieksekusi")
    other = zf.run_filter_proxy(2)
    check("filter lain dilaporkan, bukan ditebak",
          bool(other.get("skipped_reason")) and other.get("deleted") == 0, other)
    check("nama filter disebut di pesan",
          "Update DiskSpace" in other["skipped_reason"], other["skipped_reason"])

    # PurgeWhenFull pada storage Default (18.43% terpakai): ambang 85% belum
    # tercapai, jadi tidak ada yang dihapus dan alasannya dilaporkan.
    DELETED.clear()
    zf.save_filter_settings({"filter_id": 1, "storage_scope": 1,
                             "used_percent": 85})
    run = zf.run_filter_proxy(1, 1, True)
    check("tidak menghapus saat disk di bawah ambang", not DELETED, DELETED)
    check("alasan penolakan dilaporkan", bool(run.get("skipped_reason")), run)
    check("storage yang diukur disebut Default",
          run.get("storage_name") == "Default", run.get("storage_name"))

    # Ambang 5% (Default terpakai 18.43%) -> filter benar-benar berjalan.
    zf.save_filter_settings({"filter_id": 1, "storage_scope": 1, "used_percent": 5,
                             "limit": 2})
    DELETED.clear()
    run = zf.run_filter_proxy(1, 1, True)
    check("filter berjalan saat ambang terlampaui", run.get("deleted", 0) > 0, run)
    check("penghapusan lewat endpoint events/<id>.json",
          all(p.startswith("events/") for p in DELETED), DELETED)
    check("maksimal 2 rekaman (limit)", len(DELETED) <= 2, DELETED)

    print("\n[14] Pembuat aturan purge: dua pemicu sekaligus")
    built = zf.build_rule("Purge NewStorage 15%", 2, True, 15, True, 14,
                          "dashboard", True, 60, 100)
    terms = built["query"]["terms"]
    check("nama aturan dipakai apa adanya",
          built["name"] == "Purge NewStorage 15%", built["name"])
    check("sisa 15% -> terpakai 85",
          built["used_percent"] == 85, built["used_percent"])
    check("sisa 15% dikembalikan", built["free_percent"] == 15.0,
          built["free_percent"])
    check("term DiskPercent >= 85",
          int(zf.find_term(terms, "DiskPercent")["val"]) == 85, terms)
    check("term StartDateTime < batas umur ada",
          zf.find_term(terms, "StartDateTime") is not None, terms)
    check("batas umur memakai format DATETIME",
          len(built["retention_cutoff"]) == 19, built["retention_cutoff"])
    check("term StorageId = 2 (satu storage)",
          int(zf.find_term(terms, "StorageId")["val"]) == 2, terms)
    check("pengaman Archived = 0 ikut",
          zf.find_term(terms, "Archived") is not None, terms)
    check("pengaman EndDateTime IS NOT NULL ikut",
          "IS NOT" in str(zf.find_term(terms, "EndDateTime")["op"]), terms)
    check("pengaman Locked = 0 ikut",
          zf.find_term(terms, "Locked") is not None, terms)
    check("limit diteruskan", built["query"]["limit"] == 100,
          built["query"]["limit"])
    check("interval diteruskan", built["execute_interval"] == 60,
          built["execute_interval"])
    check("dua pemicu dilaporkan",
          built["triggers"] == {"free_storage": True, "retention": True},
          built["triggers"])
    check("penjelasan bahasa operator terisi", len(zf.describe_rule(built)) >= 3,
          zf.describe_rule(built))

    print("\n[15] Pemicu tunggal & cakupan seluruh storage")
    free_only = zf.build_rule("Hanya Kapasitas", "all", True, 5, False, None)
    check("tanpa retensi -> tanpa term StartDateTime",
          zf.find_term(free_only["query"]["terms"], "StartDateTime") is None,
          free_only["query"]["terms"])
    check("sisa 5% -> terpakai 95", free_only["used_percent"] == 95,
          free_only["used_percent"])
    check("All Storage -> tanpa term StorageId",
          zf.find_term(free_only["query"]["terms"], "StorageId") is None,
          free_only["query"]["terms"])
    check("All Storage -> storage_id None", free_only["storage_id"] is None,
          free_only["storage_id"])

    ret_only = zf.build_rule("Retensi 30 Hari", 1, False, None, True, 30)
    check("hanya retensi -> tanpa term DiskPercent",
          zf.find_term(ret_only["query"]["terms"], "DiskPercent") is None,
          ret_only["query"]["terms"])
    check("retensi 30 hari tercatat", ret_only["retention_days"] == 30,
          ret_only["retention_days"])
    check("term umur memakai operator <",
          zf.find_term(ret_only["query"]["terms"], "StartDateTime")["op"] == "<",
          ret_only["query"]["terms"])

    print("\n[16] Validasi menolak isian yang membahayakan")
    for label, kwargs, needle in (
        ("tanpa pemicu", dict(name="Kosong", free_pct_enabled=False,
                              retention_enabled=False), "minimal satu pemicu"),
        ("sisa 0%", dict(name="Nol", free_pct_enabled=True, free_pct=0,
                         retention_enabled=False), "1 dan 95"),
        ("sisa 96%", dict(name="Lebih", free_pct_enabled=True, free_pct=96,
                          retention_enabled=False), "1 dan 95"),
        ("retensi 0 hari", dict(name="Retensi Nol", free_pct_enabled=False,
                                retention_enabled=True, retention_days=0),
         "1 dan 3650"),
        ("retensi tanpa angka", dict(name="Tanpa Hari", free_pct_enabled=False,
                                     retention_enabled=True,
                                     retention_days=None), "wajib diisi"),
        ("nama kosong", dict(name="   ", free_pct_enabled=True, free_pct=15,
                             retention_enabled=False), "wajib diisi"),
    ):
        try:
            zf.build_rule(**kwargs)
            check(f"ditolak: {label}", False, "tidak melempar ValueError")
        except ValueError as exc:
            check(f"ditolak: {label}", needle.lower() in str(exc).lower(), str(exc))

    print("\n[17] Simpan aturan baru, keunikan nama, dan muat ulang ke form")
    before = len(DB["Filters"]["rows"])
    created = zf.save_rule({
        "filter_id": None, "name": "Purge NewStorage 15%",
        "storage_scope": 2, "free_pct_enabled": True, "free_pct": 15,
        "retention_enabled": True, "retention_days": 14,
        "background": True, "execute_interval": 120, "limit": 50,
    })
    check("aturan baru dibuat", created["created"] is True, created.get("created"))
    check("baris Filters bertambah",
          len(DB["Filters"]["rows"]) == before + 1, len(DB["Filters"]["rows"]))
    new_id = created["filter_id"]
    row = next(r for r in DB["Filters"]["rows"] if r["Id"] == new_id)
    check("AutoDelete = 1 agar ZoneMinder benar-benar menghapus",
          int(row["AutoDelete"]) == 1, row["AutoDelete"])
    check("ExecuteInterval tersimpan", int(row["ExecuteInterval"]) == 120,
          row["ExecuteInterval"])
    check("Background tersimpan", int(row["Background"]) == 1, row["Background"])
    check("penjelasan ikut dikembalikan", len(created["explanation"]) >= 3,
          created["explanation"])

    try:
        zf.save_rule({"filter_id": None, "name": "Purge NewStorage 15%",
                      "storage_scope": 1, "free_pct_enabled": True,
                      "free_pct": 20})
        check("nama ganda ditolak", False, "tidak melempar ValueError")
    except ValueError as exc:
        check("nama ganda ditolak", "sudah ada" in str(exc).lower(), str(exc))

    state = zf.read_filter_by_id(new_id)
    back = zf.rule_from_filter(state)
    check("form dimuat ulang: sisa 15%",
          abs(float(back["free_pct"]) - 15.0) < 0.01, back["free_pct"])
    check("form dimuat ulang: retensi 14 hari",
          back["retention_days"] == 14, back["retention_days"])
    check("form dimuat ulang: storage 2", back["storage_scope"] == 2,
          back["storage_scope"])
    check("form dimuat ulang: limit 50", back["limit"] == 50, back["limit"])
    check("form dimuat ulang: dua pemicu aktif",
          back["free_pct_enabled"] and back["retention_enabled"], back)

    print("\n[17b] Strategi retensi disimpan di sidecar dashboard")
    meta_file = zm_purge.DATA_DIR / zf.RULE_META_FILE
    if meta_file.is_file():
        meta_file.unlink()
    zf.save_rule({"filter_id": new_id, "name": "Purge NewStorage 15%",
                  "storage_scope": 2, "free_pct_enabled": True, "free_pct": 15,
                  "retention_enabled": True, "retention_days": 14,
                  "retention_strategy": "zoneminder", "background": True,
                  "execute_interval": 120, "limit": 50})
    check("sidecar dibuat", meta_file.is_file(), str(meta_file))
    check("strategi terbaca kembali",
          zf.rule_strategy(new_id) == "zoneminder", zf.rule_strategy(new_id))
    check("strategi tidak ditulis ke Query_json",
          "retention_strategy" not in zf.dump_query(zf.read_filter_by_id(new_id)["query"]),
          zf.dump_query(zf.read_filter_by_id(new_id)["query"]))
    check("form memuat strategi yang tersimpan",
          zf.rule_from_filter(zf.read_filter_by_id(new_id))["retention_strategy"]
          == "zoneminder",
          zf.rule_from_filter(zf.read_filter_by_id(new_id)))
    frozen = zf.refresh_retention(new_id)
    check("strategi zoneminder -> tanggal TIDAK disegarkan",
          frozen["refreshed"] is False, frozen)
    check("alasan dihormatinya pilihan dijelaskan",
          "TIDAK disegarkan" in frozen["message"], frozen["message"])

    zf.save_rule({"filter_id": new_id, "name": "Purge NewStorage 15%",
                  "storage_scope": 2, "free_pct_enabled": True, "free_pct": 15,
                  "retention_enabled": True, "retention_days": 14,
                  "retention_strategy": "dashboard", "background": True,
                  "execute_interval": 120, "limit": 50})
    check("kembali ke dashboard -> strategi berubah",
          zf.rule_strategy(new_id) == "dashboard", zf.rule_strategy(new_id))
    check("save_rule selalu menyertakan daftar warnings",
          isinstance(zf.save_rule({"filter_id": new_id,
                                   "name": "Purge NewStorage 15%",
                                   "storage_scope": 2, "free_pct_enabled": True,
                                   "free_pct": 15}).get("warnings"), list),
          "kunci warnings hilang")

    print("\n[18] Retensi diperbarui (tanggal potong tidak boleh basi)")
    stale = dict(state["query"])
    stale["terms"] = [dict(t) for t in state["query"]["terms"]]
    term = zf.find_term(stale["terms"], "StartDateTime")
    term["val"] = "2020-01-01 00:00:00"
    with zf.db_connect() as conn:
        with conn.cursor() as cursor:
            col = zf._query_column(cursor)
            cursor.execute(f"UPDATE Filters SET `{col}`=%s WHERE Id=%s",
                           (zf.dump_query(stale), new_id))
        conn.commit()
    refreshed = zf.refresh_retention(new_id)
    check("tanggal potong basi disegarkan", refreshed["refreshed"] is True,
          refreshed)
    check("cutoff baru bukan tahun 2020",
          "2020" not in refreshed["cutoff"], refreshed["cutoff"])
    again = zf.refresh_retention(new_id)
    check("penyegaran kedua tidak mengubah apa pun",
          again["refreshed"] is False, again)

    # Halaman memanggil refresh setiap kali dibuka. Toleransi harus menahan
    # penulisan ulang untuk selisih beberapa detik.
    audit_before = len((zm_purge.AUDIT_FILE.read_text(encoding="utf-8")
                        ).splitlines()) if zm_purge.AUDIT_FILE.is_file() else 0
    for _ in range(3):
        zf.status(new_id)
    audit_after = len((zm_purge.AUDIT_FILE.read_text(encoding="utf-8")
                       ).splitlines()) if zm_purge.AUDIT_FILE.is_file() else 0
    check("membuka halaman berulang tidak menulis audit",
          audit_after == audit_before, (audit_before, audit_after))

    # Selisih lebih dari toleransi tetap harus disegarkan -- dan jumlah hari
    # yang dibaca operator tidak boleh berubah karena penyegaran itu.
    stale2 = zf.read_filter_by_id(new_id)
    q = dict(stale2["query"])
    q["terms"] = [dict(t) for t in stale2["query"]["terms"]]
    t2 = zf.find_term(q["terms"], "StartDateTime")
    drift = datetime.datetime.now() - datetime.timedelta(days=14, hours=3)
    t2["val"] = drift.strftime("%Y-%m-%d %H:%M:%S")
    with zf.db_connect() as conn2:
        with conn2.cursor() as cur2:
            col2 = zf._query_column(cur2)
            cur2.execute(f"UPDATE Filters SET `{col2}`=%s WHERE Id=%s",
                         (zf.dump_query(q), new_id))
        conn2.commit()
    ref2 = zf.refresh_retention(new_id)
    check("selisih 3 jam tetap disegarkan", ref2["refreshed"] is True, ref2)
    check("penyegaran tidak mengubah jumlah hari yang dibaca operator",
          ref2["days"] == 14, ref2["days"])
    plain = zf.refresh_retention(1)
    check("filter tanpa retensi tidak disentuh",
          plain["refreshed"] is False, plain)

    print("\n[19] Pratinjau dari isian form (belum tersimpan)")
    set_request(fake, {"name": "Pratinjau Retensi", "storage_scope": "all",
                       "free_pct_enabled": False, "retention_enabled": True,
                       "retention_days": 14, "limit": 100})
    pbody = unwrap(views["api_filters_rule_preview"])
    check("preview form -> 200", pbody["status"] == 200, pbody)
    check("preview form menghitung 3 rekaman lama",
          pbody["body"]["matched"] == 3, pbody["body"].get("matched"))
    check("preview form menyebut cakupan seluruh storage",
          str(pbody["body"]["storage_scope_label"]).startswith("Seluruh Storage"),
          pbody["body"].get("storage_scope_label"))
    check("preview form mengirim penjelasan",
          len(pbody["body"]["explanation"]) >= 2, pbody["body"].get("explanation"))

    set_request(fake, {"name": "Salah", "free_pct_enabled": False,
                       "retention_enabled": False})
    check("preview form tanpa pemicu -> 400",
          unwrap(views["api_filters_rule_preview"])["status"] == 400,
          unwrap(views["api_filters_rule_preview"]))

    set_request(fake, {"name": "Susun", "storage_scope": 2,
                       "free_pct_enabled": True, "free_pct": 15})
    rbody = unwrap(views["api_filters_rule"])
    check("susun aturan -> 200", rbody["status"] == 200, rbody)
    check("susun aturan menyebut storage terukur",
          rbody["body"]["measured_storage"]["name"] == "NewStorage",
          rbody["body"].get("measured_storage"))
    check("susun aturan menerjemahkan 15% -> 85",
          rbody["body"]["used_percent"] == 85, rbody["body"].get("used_percent"))

    print("\n[20] Jalankan sekali lewat aturan retensi")
    # Tanggal potong di atas sengaja dibuat basi; simpan ulang dengan retensi
    # 14 hari supaya aturan kembali bermakna untuk data uji (event 2026-01).
    zf.save_rule({"filter_id": new_id, "name": "Purge NewStorage 15%",
                  "storage_scope": 2, "free_pct_enabled": True,
                  "free_pct": 15, "retention_enabled": True,
                  "retention_days": 14, "background": True,
                  "execute_interval": 120, "limit": 50})
    DELETED.clear()
    run = zf.run_rule_once(new_id, confirm=True)
    check("rekaman lama benar-benar dihapus", run["deleted"] == 2, run)
    check("penghapusan lewat events/<id>.json",
          all(p.startswith("events/") for p in DELETED), DELETED)
    check("ukuran dibebaskan dihitung", run["freed_bytes"] == 3000,
          run["freed_bytes"])
    check("tanggal potong dilaporkan", bool(run["retention_cutoff"]), run)
    check("retensi 14 hari terbaca", run["retention_days"] == 14, run)
    check("rekaman terkunci tidak ikut dihapus",
          "events/106.json" not in DELETED, DELETED)
    check("rekaman terarsip tidak ikut dihapus",
          "events/105.json" not in DELETED, DELETED)
    check("rekaman berjalan tidak ikut dihapus",
          "events/104.json" not in DELETED, DELETED)

    DELETED.clear()
    cap = zf.save_rule({"filter_id": None, "name": "Hanya Kapasitas",
                        "storage_scope": 1, "free_pct_enabled": True,
                        "free_pct": 15, "retention_enabled": False,
                        "execute_interval": 60, "limit": 10})
    cap_run = zf.run_rule_once(cap["filter_id"], confirm=True)
    check("pemicu kapasitas belum tercapai -> tidak menghapus",
          cap_run["deleted"] == 0 and not DELETED, cap_run)
    check("alasan belum tercapai dilaporkan",
          "85" in str(cap_run.get("skipped_reason")),
          cap_run.get("skipped_reason"))
    check("storage yang diukur Default", cap_run["storage_name"] == "Default",
          cap_run["storage_name"])

    print("\n[20b] Aturan yang bukan penghapus ditolak")
    try:
        zf.run_rule_once(2, confirm=True)
        check("AutoDelete=0 ditolak", False, "tidak melempar ValueError")
    except ValueError as exc:
        check("AutoDelete=0 ditolak", "bukan filter penghapus" in str(exc), str(exc))

    # Isian form DISIMPAN dulu sebelum eksekusi, supaya yang dijalankan sama
    # dengan yang dilihat operator di modal konfirmasi.
    set_request(fake, {"filter_id": new_id, "confirm": "DELETE",
                       "name": "Purge NewStorage 15%", "storage_scope": 2,
                       "free_pct_enabled": True, "free_pct": 25,
                       "retention_enabled": True, "retention_days": 14,
                       "execute_interval": 120, "limit": 50})
    DELETED.clear()
    rbody = unwrap(views["api_filters_run_once"])
    check("run-once lewat route -> 200", rbody["status"] == 200, rbody)
    check("run-once menyimpan isian form lebih dulu",
          rbody["body"].get("saved_before_run") is True, rbody["body"])
    stored = zf.read_filter_by_id(new_id)
    check("ambang yang dieksekusi = isian form (sisa 25% -> 75 terpakai)",
          int(zf.find_term(stored["query"]["terms"], "DiskPercent")["val"]) == 75,
          stored["query"]["terms"])
    check("run-once route melaporkan hasil",
          "deleted" in rbody["body"], rbody["body"])
    check("run-once mengembalikan filter_id agar halaman mengikuti aturan",
          rbody["body"].get("filter_id") == new_id, rbody["body"].get("filter_id"))
    check("hasil run-once punya kunci lengkap untuk modal/halaman",
          all(k in rbody["body"] for k in (
              "deleted", "failed", "freed_human", "matched", "matched_human",
              "storage_name", "storage_scope", "threshold_used_percent",
              "current_used_percent", "skipped_reason")),
          sorted(rbody["body"]))

    print("\n[21] Hapus aturan tidak menyentuh filter lain")
    before_ids = {r["Id"] for r in DB["Filters"]["rows"]}
    gone = zf.delete_rule(cap["filter_id"])
    after_ids = {r["Id"] for r in DB["Filters"]["rows"]}
    check("aturan terhapus dari tabel",
          cap["filter_id"] not in after_ids, sorted(after_ids))
    check("hanya satu baris yang hilang",
          len(before_ids - after_ids) == 1, sorted(before_ids - after_ids))
    check("pesan menjelaskan rekaman tidak disentuh",
          "Rekaman" in gone["message"] or "rekaman" in gone["message"],
          gone["message"])
    try:
        zf.delete_rule(999)
        check("hapus aturan tak dikenal -> LookupError", False, "tidak melempar")
    except LookupError as exc:
        check("hapus aturan tak dikenal -> LookupError", True, exc)

    print("\n[22] Status mengirim isian form & strategi retensi")
    data = zf.status(new_id)
    check("status mengirim rule",
          data["rule"] and data["rule"]["name"] == "Purge NewStorage 15%",
          data["rule"])
    check("status mengirim strategi retensi",
          len(data["retention_strategies"]) == 2,
          data.get("retention_strategies"))
    check("status menyertakan batas nilai",
          "free_storage_percent" in data["limits"], data["limits"])

    print("\n[22b] Batas retensi tidak membatasi nilai lama yang sah")
    check("retention_cutoff(5000) tetap dihitung (data lama)",
          len(zf.retention_cutoff(5000)) == 19, zf.retention_cutoff(5000))
    try:
        zf.retention_cutoff(0)
        check("retention_cutoff(0) ditolak", False, "tidak melempar ValueError")
    except ValueError as exc:
        check("retention_cutoff(0) ditolak", "lebih dari 0" in str(exc), str(exc))

    print("\n[23] Kontrak halaman filters.html (tanpa browser)")
    # Halaman diuji sebagai KONTRAK: kalimat yang wajib dibaca operator, nilai
    # default yang wajib ada, dan nama field payload yang benar-benar dipakai
    # JavaScript harus cocok dengan yang dikirim backend. Ini menangkap
    # "payload berubah tapi halaman tidak" tanpa perlu menjalankan browser.
    page = (HERE / "filters.html").read_text(encoding="utf-8")

    wajib_kalimat = (
        "Nama Aturan Purge",
        "Target Storage",
        "Seluruh Storage",
        "Pilih satu storage tertentu atau pilih",
        "Sisa Ruang Kosong",
        "Masa Penyimpanan",
        "Run filter in background",
        "Batas Maksimal Hapus per Siklus",
        "Cek Target",
        "Perbarui Disk Space",
        "Simpan Aturan Purge",
        "Jalankan Sekali Sekarang",
        "Mode Lanjutan",
        "Rekaman yang masih berjalan",
        "sudah di-archive",
        "Jadwal Cek (detik)",
        "Event::delete()",
    )
    for kalimat in wajib_kalimat:
        check(f'halaman memuat "{kalimat}"', kalimat in page, "tidak ditemukan")

    for attr in ('id="inputFreePct"', 'min="1" max="95"',
                 'id="chkFree"', 'id="chkRetention"', 'id="inputDays"',
                 'min="1" max="3650"', 'id="inputInterval"', 'value="60"',
                 'id="inputLimit"', 'id="selectStorage"', 'id="chkBackground"',
                 'id="btnPreview"', 'id="btnSave"', 'id="btnRunNow"',
                 'id="btnUpdateDisk"', 'id="confirmModal"',
                 'id="btnToggleAdvanced"'):
        check(f"halaman punya {attr}", attr in page, "tidak ditemukan")

    check("default sisa ruang kosong 15",
          'id="inputFreePct"' in page and 'value="15"' in page, "value 15 hilang")

    # Payload backend harus memuat SEMUA field yang dibaca JavaScript.
    STATUS_KEYS = [
        ("db", "available"), ("storage", "ok"), ("storage", "areas"),
        ("storage", "error"), ("filters", None), ("filter", "query"),
        ("filter", "id"), ("filter", "name"), ("filter", "auto_delete"),
        ("rule", "name"), ("rule", "free_pct"), ("rule", "free_pct_enabled"),
        ("rule", "retention_days"), ("rule", "retention_enabled"),
        ("rule", "retention_strategy"), ("rule", "storage_scope"),
        ("rule", "background"), ("rule", "execute_interval"),
        ("rule", "limit"), ("logs", "ok"), ("logs", "rows"),
        ("updater", "ok"), ("updater", "background"),
        ("retention_strategies", None), ("limits", None),
    ]
    live_status = zf.status(new_id)
    for head, tail in STATUS_KEYS:
        node = live_status.get(head)
        if tail is None:
            ok = node is not None
        else:
            ok = isinstance(node, dict) and tail in node
        check(f"status.{head}.{tail} tersedia untuk halaman", ok,
              list(node) if isinstance(node, dict) else type(node).__name__)

    AREA_KEYS = ("id", "name", "used_percent", "free_percent", "used_human",
                 "total_human")
    areas = (live_status.get("storage") or {}).get("areas") or []
    check("status.storage.areas terisi", bool(areas), areas)
    if areas:
        missing = [k for k in AREA_KEYS if k not in areas[0]]
        check("field storage yang dipakai tabel tersedia", not missing, missing)

    rule_live = live_status.get("rule") or {}
    check("rule.free_pct bertipe angka",
          isinstance(rule_live.get("free_pct"), (int, float)),
          rule_live.get("free_pct"))

    set_request(fake, {"name": "Kontrak", "storage_scope": 2,
                       "free_pct_enabled": True, "free_pct": 15,
                       "retention_enabled": True, "retention_days": 14,
                       "limit": 50})
    prev = unwrap(views["api_filters_rule_preview"])["body"]
    PREVIEW_KEYS = ("matched", "matched_human", "will_delete", "delete_human",
                    "limit", "history_hole", "first_event", "last_event",
                    "ignored_terms", "storage_scope_label", "explanation",
                    "where", "guard", "rule")
    missing = [k for k in PREVIEW_KEYS if k not in prev]
    check("preview memuat semua field yang dibaca halaman", not missing, missing)
    check("preview.guard.unfinished tersedia", "unfinished" in prev["guard"],
          prev["guard"])
    check("preview.rule.triggers tersedia",
          "triggers" in prev["rule"], prev["rule"])

    set_request(fake, {"name": "Kontrak", "storage_scope": 2,
                       "free_pct_enabled": True, "free_pct": 15})
    run_body = unwrap(views["api_filters_rule"])["body"]
    check("susun aturan memuat explanation",
          isinstance(run_body.get("explanation"), list), run_body.get("explanation"))
    check("susun aturan memuat measured_storage",
          "measured_storage" in run_body, run_body.get("measured_storage"))

    print("\n" + "=" * 68)
    failed = [name for name, ok, _ in RESULTS if not ok]
    if failed:
        print(f" HASIL: {len(failed)} GAGAL dari {len(RESULTS)} pemeriksaan")
        for name in failed:
            print("   - " + name)
        return 1
    print(f" HASIL: SEMUA {len(RESULTS)} PEMERIKSAAN LULUS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
