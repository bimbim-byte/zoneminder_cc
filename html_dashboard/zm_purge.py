#!/usr/bin/env python3
"""Auto-Purge & Storage -- kelola filter PurgeWhenFull ZoneMinder dari dashboard.

==============================================================================
KENAPA MODUL INI ADA (dan kenapa ia berbicara ke DB, bukan hanya ke API)
==============================================================================
ZoneMinder 1.38.6 TIDAK mengekspor REST API untuk tabel `Filters`.
Sudah diprobe langsung ke server ini:

    GET /zm/api/filters.json            -> 404
    GET /zm/api/filters/index.json      -> 404
    GET /zm/api/filter.json             -> 404
    GET /zm/api/storage.json            -> 200  (ada, lengkap dengan
                                                 DiskTotalSpace/DiskUsedSpace)
    GET /zm/api/events/index/...        -> 200
    DELETE /zm/api/events/<id>.json     -> ada (Event::delete(): file +
                                                 Frames + Stats + baris Events)

Karena filter tidak punya API, satu-satunya jalur menulis aturan
PurgeWhenFull adalah tabel `Filters` langsung. Nama kolom Query berubah
antar versi (`Query` di 1.36, `Query_json` di 1.38), jadi kolomnya
DIDETEKSI lewat information_schema, bukan diasumsikan.

PEMAKAIAN DISK DIBACA DARI ZONEMINDER, BUKAN DARI CONTAINER DASHBOARD
---------------------------------------------------------------------
Container `camera-dashboard` hanya me-mount ./html_dashboard dan ./data.
Ia TIDAK melihat /var/cache/zoneminder/events maupun mount NFS
/mnt/zoneminder_rec. Kalau kita memanggil shutil.disk_usage(Path) di sini,
yang terukur adalah overlay filesystem container -- angka yang salah.

Satu-satunya sumber angka benar adalah container ZoneMinder, dan ia sudah
menyediakannya di /zm/api/storage.json:

    DiskTotalSpace = disk_total_space(Storage.Path)       (Storage.php)
    DiskUsedSpace  = DiskTotalSpace - disk_free_space()   (Storage.php)
    persen terpakai = round(DiskUsedSpace / DiskTotalSpace * 100)

Itu rumus yang sama dengan getDiskPercent() yang dipakai term DiskPercent
(functions.php: round((($total-$free)/$total)*100)), jadi dashboard dan
daemon zmfilter membaca angka yang sama.

SIAPA YANG MENGHAPUS
--------------------
- Latar belakang : zmfilter.pl (proses ZM sendiri). Kita hanya mengubah
                   baris `Filters`; daemon memuat ulang definisi filter
                   setiap ZM_FILTER_RELOAD_DELAY detik (default 300).
- "Jalankan Sekali": kita memanggil DELETE /zm/api/events/<id>.json,
                   sehingga penghapusan file + baris DB dilakukan kode ZM
                   sendiri (Event::delete()), bukan rmtree kita. Setiap
                   aksi dicatat ke data/purge_audit.jsonl.

DISKPERCENT DIUKUR PADA STORAGE PERTAMA
---------------------------------------
Fakta ini ditampilkan di UI, jangan disembunyikan:
  - scripts/ZoneMinder/lib/ZoneMinder/Filter.pm: DiskPercent diganti nilai
    dari ZoneMinder::Storage->find_one() -- baris storage PERTAMA -- kecuali
    Query menyertakan term StorageId.
  - web/includes/Filter.php: sama, fallback ke new Storage() bila tidak ada.
Jadi filter PurgeWhenFull bawaan mengukur storage Default (Id terkecil),
bukan NewStorage walau NewStorage yang penuh. disk_target() mereproduksi
aturan itu supaya angka di dashboard sama dengan yang dipakai zmfilter.
"""
from __future__ import annotations

import datetime
import json
import os
import pathlib
import threading

try:  # PyMySQL hanya dibutuhkan untuk baca/tulis tabel Filters.
    import pymysql
except ImportError:  # pragma: no cover
    pymysql = None

FILTER_NAME = "PurgeWhenFull"
DATA_DIR = pathlib.Path(os.getenv("DASHBOARD_DATA_DIR", "data"))
CACHE_FILE = DATA_DIR / "storage_disk_cache.json"
AUDIT_FILE = DATA_DIR / "purge_audit.jsonl"
_LOCK = threading.Lock()

# Handler ZM diisi oleh register_auto_purge(app) supaya modul ini memakai
# sesi/token/kredensial yang SAMA dengan sisa dashboard (brankas AES-GCM),
# bukan membuat jalur autentikasi kedua.
_ZM = {"get": None, "delete": None}

DEFAULT_DB = {
    "host": os.getenv("ZM_DB_HOST", "db"),
    "port": int(os.getenv("ZM_DB_PORT", "3306")),
    "user": os.getenv("ZM_DB_USER", "zmuser"),
    "name": os.getenv("ZM_DB_NAME", "zm"),
    "password": os.getenv("ZM_DB_PASS", ""),
    "password_file": os.getenv("ZM_DB_PASS_FILE", ""),
}

# Rentang yang diterima backend; frontend memakai angka yang sama.
VALUE_RANGES = {
    "free_storage_percent": (1.0, 95.0),
    "execute_interval": (10, 86400),
    "limit": (1, 10000),
}


# ============================================================================
# 1. KONVERSI PERSEN
# ============================================================================
# Operator berpikir "sisa ruang kosong", filter ZM memakai "persen terpakai".
# Sisa 15%  <->  terpakai 85.
def free_to_used(free_percent: float) -> int:
    return int(round(100.0 - float(free_percent)))


def used_to_free(used_percent: float) -> float:
    return round(100.0 - float(used_percent), 2)


# ============================================================================
# 2. QUERY JSON FILTER
# ============================================================================
def parse_query(raw) -> dict:
    """Parse Query_json jadi dict yang selalu punya 'terms' berupa list."""
    if isinstance(raw, dict):
        query = dict(raw)
    else:
        try:
            query = json.loads(raw or "")
        except (TypeError, ValueError):
            query = {}
    if not isinstance(query, dict):
        query = {}
    terms = query.get("terms")
    query["terms"] = terms if isinstance(terms, list) else []
    query.setdefault("limit", 100)
    query.setdefault("sort_field", "Id")
    query.setdefault("sort_asc", 1)
    return query


def find_term(terms: list, attr: str):
    for term in terms:
        if isinstance(term, dict) and term.get("attr") == attr:
            return term
    return None


def set_disk_percent(terms: list, used_percent: int) -> list:
    """Set ambang DiskPercent (persen TERPAKAI). Tambah term bila belum ada."""
    term = find_term(terms, "DiskPercent")
    if term is None:
        terms.append({"cnj": "and", "val": int(used_percent),
                      "attr": "DiskPercent", "op": ">="})
    else:
        term["val"] = int(used_percent)
        if not term.get("op"):
            term["op"] = ">="
        if not term.get("cnj"):
            term["cnj"] = "and"
    return terms


def safety_summary(query: dict) -> dict:
    """Term pengaman yang dibaca apa adanya (tidak diubah oleh modul ini)."""
    terms = query.get("terms") or []
    archived = find_term(terms, "Archived")
    end = find_term(terms, "EndDateTime")
    return {
        "skip_archived": bool(
            archived
            and str(archived.get("op") or "").strip() == "="
            and str(archived.get("val")) in ("0", "False", "false")
        ),
        "only_finished": bool(
            end and "IS NOT" in str(end.get("op") or "").upper()
        ),
    }


def query_storage_id(query: dict):
    """StorageId dari Query, bila ada (menentukan storage yang diukur)."""
    term = find_term(query.get("terms") or [], "StorageId")
    if not term:
        return None
    try:
        return int(term.get("val"))
    except (TypeError, ValueError):
        return None


def dump_query(query: dict) -> str:
    """Serialisasi Query_json ringkas, urutan kunci stabil (mudah di-diff)."""
    ordered = {}
    for key in ("sort_field", "terms", "limit", "sort_asc"):
        if key in query:
            ordered[key] = query[key]
    for key, value in query.items():
        ordered.setdefault(key, value)
    return json.dumps(ordered, separators=(",", ":"))


# ============================================================================
# 3. KONEKSI DATABASE ZONEMINDER
# ============================================================================
def _read_password() -> str:
    if DEFAULT_DB["password"]:
        return DEFAULT_DB["password"]
    path = DEFAULT_DB["password_file"]
    if path and os.path.isfile(path):
        try:
            with open(path, "r", encoding="utf-8") as handle:
                return handle.read().strip()
        except OSError:
            return ""
    return ""


def db_available() -> tuple:
    if pymysql is None:
        return False, (
            "Modul PyMySQL belum terpasang di container dashboard. "
            "Tambahkan 'PyMySQL' ke requirements.txt lalu rebuild: "
            "docker compose up -d --build ui-interface"
        )
    if not _read_password():
        return False, (
            "Password database ZoneMinder tidak tersedia. Isi ZM_DB_PASS atau "
            "set ZM_DB_PASS_FILE ke file docker secret."
        )
    return True, "siap"


def db_connect():
    ready, message = db_available()
    if not ready:
        raise RuntimeError(message)
    return pymysql.connect(
        host=DEFAULT_DB["host"],
        port=DEFAULT_DB["port"],
        user=DEFAULT_DB["user"],
        password=_read_password(),
        database=DEFAULT_DB["name"],
        charset="utf8mb4",
        connect_timeout=5,
        read_timeout=30,
        write_timeout=30,
        cursorclass=pymysql.cursors.DictCursor,
    )


def _columns(cursor, table: str) -> set:
    cursor.execute(
        "SELECT COLUMN_NAME AS c FROM information_schema.COLUMNS "
        "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME=%s",
        (table,),
    )
    return {row["c"] for row in cursor.fetchall()}


def _query_column(cursor) -> str:
    """Nama kolom Query: `Query_json` (1.38) atau `Query` (1.36 ke bawah)."""
    cols = _columns(cursor, "Filters")
    for name in ("Query_json", "Query"):
        if name in cols:
            return name
    raise RuntimeError(
        "Tabel Filters tidak punya kolom Query_json maupun Query. "
        "Skema database ZoneMinder tidak dikenali."
    )


# ============================================================================
# 4. STATUS STORAGE (angka dari container ZoneMinder)
# ============================================================================
def _handler(name: str):
    """Ambil fungsi milik app.py saat dipanggil, bukan saat modul diimpor.

    app.py mendefinisikan zm_api_get()/zm_delete() SETELAH blok registrasi,
    jadi referensi harus diselesaikan secara lazy. Kalau tidak, nilainya
    sudah None saat halaman pertama kali dipakai.
    """
    handler = _ZM.get(name)
    if handler is None:
        raise RuntimeError(
            "Handler ZoneMinder belum dipasang. Pastikan register_auto_purge(app) "
            "dipanggil dari app.py setelah zm_api_get/zm_delete didefinisikan."
        )
    return handler


def _zm_get(path: str):
    return _handler("get")(path)


def _zm_delete(path: str) -> int:
    return _handler("delete")(path)


def _percent(used_bytes, total_bytes) -> float:
    try:
        total = float(total_bytes or 0)
        used = float(used_bytes or 0)
    except (TypeError, ValueError):
        return 0.0
    if total <= 0:
        return 0.0
    return round(used * 100.0 / total, 2)


def _human_bytes(value) -> str:
    try:
        num = float(value or 0)
    except (TypeError, ValueError):
        return "-"
    for unit in ("B", "KB", "MB", "GB", "TB", "PB"):
        if abs(num) < 1024.0 or unit == "PB":
            return f"{int(num)} B" if unit == "B" else f"{num:.1f} {unit}"
        num /= 1024.0
    return f"{num:.1f} PB"


def read_storage_areas() -> dict:
    """Daftar storage ZM + pemakaian nyata, diurutkan dari Id terkecil."""
    data = _zm_get("storage.json")
    rows = []
    if isinstance(data, dict):
        raw = data.get("storage") or data.get("storages") or []
        if isinstance(raw, dict):
            raw = [raw]
        for entry in raw:
            node = entry.get("Storage", entry) if isinstance(entry, dict) else None
            if isinstance(node, dict):
                rows.append(node)
    if not rows:
        return {"ok": False, "areas": [],
                "error": "ZoneMinder tidak mengembalikan data storage."}

    areas = []
    for node in rows:
        total = node.get("DiskTotalSpace")
        used = node.get("DiskUsedSpace")
        used_pct = _percent(used, total)
        free_bytes = None
        if total is not None and used is not None:
            try:
                free_bytes = int(total) - int(used)
            except (TypeError, ValueError):
                free_bytes = None
        areas.append({
            "id": node.get("Id"),
            "name": node.get("Name") or f"Storage {node.get('Id')}",
            "path": node.get("Path") or "",
            "type": node.get("Type") or "local",
            "scheme": node.get("Scheme") or "",
            "enabled": bool(node.get("Enabled", True)),
            "do_delete": bool(node.get("DoDelete", True)),
            "total_bytes": total,
            "used_bytes": used,
            "used_percent": used_pct,
            "free_percent": round(100.0 - used_pct, 2),
            "free_bytes": free_bytes,
            "total_human": _human_bytes(total),
            "used_human": _human_bytes(used),
        })
    areas.sort(key=lambda a: (a["id"] is None, a["id"] or 0))
    return {"ok": True, "areas": areas}


def disk_target(areas: list, storage_id=None):
    """Storage yang BENAR-BENAR diukur filter DiskPercent (lihat Filter.pm)."""
    if not areas:
        return None
    if storage_id is not None:
        for area in areas:
            if area.get("id") == storage_id:
                return area
    return areas[0]


def db_storage_usage() -> dict:
    """Ukuran database ZoneMinder sendiri (bukan storage rekaman)."""
    try:
        with db_connect() as conn, conn.cursor() as cursor:
            cursor.execute(
                "SELECT COALESCE(SUM(data_length+index_length),0) AS bytes, "
                "COUNT(*) AS tables FROM information_schema.tables "
                "WHERE table_schema=%s",
                (DEFAULT_DB["name"],),
            )
            row = cursor.fetchone() or {}
        size = int(row.get("bytes") or 0)
        return {"ok": True, "bytes": size, "tables": int(row.get("tables") or 0),
                "human": _human_bytes(size)}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}


def events_summary() -> dict:
    """Ringkasan rekaman: jumlah, ukuran, yang belum punya ukuran, terarsip."""
    try:
        with db_connect() as conn, conn.cursor() as cursor:
            cursor.execute(
                "SELECT COUNT(*) AS n, COALESCE(SUM(DiskSpace),0) AS bytes, "
                "COALESCE(SUM(DiskSpace IS NULL),0) AS unknown_size, "
                "COALESCE(SUM(Archived=1),0) AS archived, "
                "COALESCE(SUM(EndDateTime IS NOT NULL),0) AS finished "
                "FROM Events"
            )
            row = cursor.fetchone() or {}
        total = int(row.get("bytes") or 0)
        return {
            "ok": True,
            "count": int(row.get("n") or 0),
            "bytes": total,
            "human": _human_bytes(total),
            "unknown_size": int(row.get("unknown_size") or 0),
            "archived": int(row.get("archived") or 0),
            "finished": int(row.get("finished") or 0),
        }
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}


# ============================================================================
# 5. FILTER PurgeWhenFull -- BACA
# ============================================================================
def read_filter() -> dict:
    with db_connect() as conn, conn.cursor() as cursor:
        query_col = _query_column(cursor)
        cursor.execute(
            f"SELECT Id, Name, Background, AutoDelete, Concurrent, "
            f"ExecuteInterval, `{query_col}` AS QueryJson FROM Filters "
            f"WHERE Name=%s LIMIT 1",
            (FILTER_NAME,),
        )
        row = cursor.fetchone()
    if not row:
        raise LookupError(
            f"Filter '{FILTER_NAME}' tidak ditemukan di database ZoneMinder. "
            "Filter ini dibuat otomatis saat instalasi ZM."
        )
    query = parse_query(row.get("QueryJson"))
    term = find_term(query["terms"], "DiskPercent")
    try:
        used = int(round(float(term.get("val")))) if term else 95
    except (TypeError, ValueError):
        used = 95
    return {
        "id": row["Id"],
        "name": row["Name"],
        "background": int(row.get("Background") or 0) == 1,
        "auto_delete": int(row.get("AutoDelete") or 0) == 1,
        "concurrent": int(row.get("Concurrent") or 0) == 1,
        "execute_interval": int(row.get("ExecuteInterval") or 60),
        "limit": int(query.get("limit") or 100),
        "used_percent": used,
        "free_percent": used_to_free(used),
        "safety": safety_summary(query),
        "storage_id": query_storage_id(query),
        "query": query,
    }


# ============================================================================
# 6. VALIDASI + SIMPAN
# ============================================================================
def _num(payload: dict, key: str, cast=float):
    if key not in payload or payload[key] in ("", None):
        raise ValueError(f"Nilai '{key}' wajib diisi.")
    try:
        value = cast(payload[key])
    except (TypeError, ValueError):
        raise ValueError(f"Nilai '{key}' harus berupa angka.") from None
    low, high = VALUE_RANGES[key]
    if not (low <= value <= high):
        raise ValueError(f"Nilai '{key}' harus di antara {low:g} dan {high:g}.")
    return value


def validate_settings(payload: dict) -> dict:
    """Validasi payload; dipakai endpoint DAN self-check."""
    free = _num(payload, "free_storage_percent", float)
    interval = _num(payload, "execute_interval", int)
    limit = _num(payload, "limit", int)
    background = str(payload.get("background", "1")).strip().lower() in {
        "1", "true", "on", "yes"
    }
    return {
        "free_percent": round(free, 2),
        "used_percent": free_to_used(free),
        "execute_interval": int(interval),
        "limit": int(limit),
        "background": background,
    }


def save_filter(payload: dict) -> dict:
    values = validate_settings(payload)
    with _LOCK:
        with db_connect() as conn:
            with conn.cursor() as cursor:
                query_col = _query_column(cursor)
                cursor.execute(
                    f"SELECT Id, `{query_col}` AS QueryJson FROM Filters "
                    f"WHERE Name=%s LIMIT 1",
                    (FILTER_NAME,),
                )
                row = cursor.fetchone()
                if not row:
                    raise LookupError(f"Filter '{FILTER_NAME}' tidak ditemukan.")
                query = parse_query(row.get("QueryJson"))
                set_disk_percent(query["terms"], values["used_percent"])
                query["limit"] = values["limit"]
                cursor.execute(
                    f"UPDATE Filters SET `{query_col}`=%s, ExecuteInterval=%s, "
                    f"Background=%s WHERE Id=%s",
                    (
                        dump_query(query),
                        values["execute_interval"],
                        1 if values["background"] else 0,
                        row["Id"],
                    ),
                )
            conn.commit()
    _audit({"action": "save_settings", **values})
    return values


# ============================================================================
# 7. AUDIT
# ============================================================================
def _audit(entry: dict) -> None:
    try:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        entry = dict(entry, at=datetime.datetime.now().isoformat(timespec="seconds"))
        with AUDIT_FILE.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except OSError:
        pass  # audit tidak boleh menggagalkan operasi utama


def read_audit(limit: int = 10) -> list:
    if not AUDIT_FILE.is_file():
        return []
    try:
        lines = AUDIT_FILE.read_text(encoding="utf-8").splitlines()[-limit:]
    except OSError:
        return []
    out = []
    for line in reversed(lines):
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        entry.pop("items", None)  # daftar per-event terlalu panjang untuk UI
        out.append(entry)
    return out


# ============================================================================
# 8. JALANKAN SEKALI (mirror logika zmfilter untuk filter ini)
# ============================================================================
def _candidates(limit: int) -> list:
    """Event yang cocok dengan PurgeWhenFull: belum diarsip, sudah selesai."""
    with db_connect() as conn, conn.cursor() as cursor:
        cursor.execute(
            "SELECT Id, MonitorId, COALESCE(DiskSpace,0) AS DiskSpace, "
            "StartDateTime FROM Events WHERE Archived=0 "
            "AND EndDateTime IS NOT NULL AND Locked=0 "
            "ORDER BY Id ASC LIMIT %s",
            (int(limit),),
        )
        return list(cursor.fetchall())


def run_once(confirm: bool = False) -> dict:
    """Satu putaran pembersihan. Hanya berjalan bila ambang sudah terlampaui."""
    state = read_filter()
    storage = read_storage_areas()
    if not storage.get("ok"):
        raise RuntimeError(storage.get("error") or "Data storage tidak terbaca.")
    target = disk_target(storage["areas"], state.get("storage_id"))
    used_now = target["used_percent"] if target else 0.0
    threshold = state["used_percent"]
    storage_name = target["name"] if target else "-"

    result = {
        "threshold_used_percent": threshold,
        "threshold_free_percent": used_to_free(threshold),
        "current_used_percent": used_now,
        "storage_name": storage_name,
        "storage_id": target["id"] if target else None,
        "limit": state["limit"],
        "matched": 0,
        "deleted": 0,
        "failed": 0,
        "freed_bytes": 0,
        "freed_human": _human_bytes(0),
        "skipped_reason": None,
        "items": [],
    }

    if used_now < threshold:
        result["skipped_reason"] = (
            f"Pemakaian storage {storage_name} saat ini {used_now:.2f}%, "
            f"sedangkan ambang hapus {threshold}%. Belum ada rekaman yang "
            "perlu dihapus, jadi tidak ada yang diubah."
        )
        return result
    if not confirm:
        raise ValueError("Konfirmasi penghapusan tidak diterima.")

    rows = _candidates(state["limit"])
    result["matched"] = len(rows)
    for row in rows:
        event_id = int(row["Id"])
        size = int(row.get("DiskSpace") or 0)
        status = _zm_delete(f"events/{event_id}.json")
        if status in (200, 201, 204):
            result["deleted"] += 1
            result["freed_bytes"] += size
            result["items"].append({"id": event_id, "monitor": row.get("MonitorId"),
                                    "bytes": size, "status": "dihapus"})
        else:
            result["failed"] += 1
            result["items"].append({"id": event_id, "monitor": row.get("MonitorId"),
                                    "bytes": size,
                                    "status": f"gagal (HTTP {status})"})

    result["freed_human"] = _human_bytes(result["freed_bytes"])
    _audit({"action": "run_once", "deleted": result["deleted"],
            "failed": result["failed"], "freed_bytes": result["freed_bytes"],
            "threshold": threshold, "storage": storage_name,
            "current": used_now, "items": result["items"][:200]})
    return result


# ============================================================================
# 9. PERBARUI DATA DISK SPACE
# ============================================================================
# PENTING -- apa sebenarnya "Update used disk space" di ZoneMinder:
#   Itu BUKAN kolom di tabel Storage, melainkan AKSI pada filter
#   (web/lang/en_gb.php: 'FilterUpdateDiskSpace' => 'Update used disk space';
#   skema db/zm_create.sql.in kolom `Filters`.`UpdateDiskSpace`).
#   Saat filter dengan bendera itu dijalankan, zmfilter.pl menghitung ulang
#   `Events`.`DiskSpace` tiap event (zmfilter.pl:366-377 -> Event::DiskSpace()
#   -> folder_size()). Kode tersebut HANYA berjalan di dalam container
#   ZoneMinder karena butuh akses ke folder event; container dashboard tidak
#   melihat folder itu, jadi TIDAK boleh mencoba menghitung sendiri.
#
# Karena itu tombol di UI melakukan hal yang benar-benar bisa dilakukannya:
#   1. Mengambil angka pemakaian disk terbaru dari ZM API (rumus sama dengan
#      filter DiskPercent).
#   2. Menyegarkan cache tampilan + mencatat ke audit.
#   3. MELAPORKAN apakah filter "Update DiskSpace" milik ZM sedang ada dan
#      aktif, sehingga operator tahu ke mana harus pergi untuk menghitung
#      ulang ukuran rekaman di database.
DISKSPACE_FILTER = "Update DiskSpace"


def read_diskspace_filter():
    """Status filter bawaan ZM yang menghitung ulang Events.DiskSpace."""
    try:
        with db_connect() as conn, conn.cursor() as cursor:
            cursor.execute(
                "SELECT Id, Name, Background, ExecuteInterval, AutoDelete "
                "FROM Filters WHERE Name=%s LIMIT 1",
                (DISKSPACE_FILTER,),
            )
            row = cursor.fetchone()
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
    if not row:
        return {"ok": False, "found": False,
                "error": f"Filter '{DISKSPACE_FILTER}' tidak ada di database."}
    return {
        "ok": True,
        "found": True,
        "id": row["Id"],
        "background": int(row.get("Background") or 0) == 1,
        "execute_interval": int(row.get("ExecuteInterval") or 60),
    }


def update_disk_space() -> dict:
    """Segarkan angka pemakaian disk dari ZoneMinder, lalu simpan cache-nya.

    ZoneMinder menghitung pemakaian dari filesystem container ZM (termasuk
    mount NFS), jadi angka WAJIB diambil dari ZM API, bukan diukur dari
    container dashboard.

    Bila tabel Storage punya kolom DiskSpace, nilainya juga disinkronkan
    dengan SUM(Events.DiskSpace) per storage. Kolom itu tidak dipakai filter
    mana pun di ZM (Storage::event_disk_space() menghitung langsung dari
    Events), tetapi berguna sebagai ringkasan jumlah rekaman per storage.
    """
    storage = read_storage_areas()
    events = events_summary()
    updater = read_diskspace_filter()
    synced, notes = [], []

    if storage.get("ok"):
        try:
            with db_connect() as conn, conn.cursor() as cursor:
                cursor.execute(
                    "SELECT StorageId, COALESCE(SUM(DiskSpace),0) AS bytes "
                    "FROM Events WHERE StorageId IS NOT NULL GROUP BY StorageId"
                )
                per_area = {int(r["StorageId"]): int(r["bytes"])
                            for r in cursor.fetchall()}
                cols = _columns(cursor, "Storage")
                if "DiskSpace" in cols:
                    for area in storage["areas"]:
                        if area.get("id") is None:
                            continue
                        with conn.cursor() as sub:
                            sub.execute(
                                "UPDATE Storage SET DiskSpace=%s WHERE Id=%s",
                                (per_area.get(int(area["id"]), 0), area["id"]),
                            )
                    conn.commit()
                    synced.append(
                        "Kolom Storage.DiskSpace diperbarui dari total Events.")
                else:
                    notes.append(
                        "Tabel Storage tidak punya kolom DiskSpace pada skema "
                        "ini; angka hanya ditampilkan di dashboard.")
                for area in storage["areas"]:
                    area["events_bytes"] = per_area.get(int(area["id"] or 0), 0)
                    area["events_human"] = _human_bytes(area["events_bytes"])
        except Exception as exc:  # noqa: BLE001
            notes.append("Sinkronisasi ke ZoneMinder dilewati: "
                         f"{type(exc).__name__}: {exc}")

    if updater.get("found") and updater.get("background"):
        notes.append(
            f"Filter '{DISKSPACE_FILTER}' milik ZoneMinder aktif (cek tiap "
            f"{updater['execute_interval']} detik), jadi ukuran rekaman "
            "dihitung ulang otomatis oleh ZoneMinder.")
    elif updater.get("found"):
        notes.append(
            f"Filter '{DISKSPACE_FILTER}' ada tetapi NONAKTIF. Ukuran rekaman "
            "di database tidak dihitung ulang, sehingga angka 'ukuran rekaman' "
            "dan total di atas bisa lebih kecil dari kenyataan. Aktifkan filter "
            "itu di konsol ZoneMinder (Filter -> Update DiskSpace -> Run filter "
            "in background).")
    else:
        notes.append(
            f"Filter '{DISKSPACE_FILTER}' tidak ditemukan di database. Hitung "
            "ulang ukuran rekaman dilakukan ZoneMinder lewat filter tersebut; "
            "tanpa filter itu, ukuran rekaman bisa tidak akurat.")

    if events.get("unknown_size"):
        notes.append(
            f"{events['unknown_size']} rekaman belum punya ukuran di database.")

    payload = {
        "at": datetime.datetime.now().isoformat(timespec="seconds"),
        "storage": storage,
        "events": events,
        "updater": updater,
        "synced": synced,
        "notes": notes,
    }
    try:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        CACHE_FILE.write_text(json.dumps(payload, ensure_ascii=False, indent=2),
                              encoding="utf-8")
    except OSError as exc:
        notes.append(f"Cache tidak bisa ditulis: {exc}")
    _audit({"action": "update_disk_space", "synced": synced, "notes": notes})
    return payload


def read_cache():
    if not CACHE_FILE.is_file():
        return None
    try:
        data = json.loads(CACHE_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


# ============================================================================
# 10. STATUS GABUNGAN UNTUK UI
# ============================================================================
def status() -> dict:
    ready, message = db_available()
    out = {
        "db": {"available": ready, "message": message},
        "storage": {"ok": False, "error": message, "areas": []},
        "target": None,
        "filter": None,
        "filter_error": None,
        "db_storage": db_storage_usage(),
        "events": events_summary(),
        "updater": read_diskspace_filter() if ready else {"ok": False},
        "cache": read_cache(),
        "audit": read_audit(10),
        "limits": VALUE_RANGES,
    }

    try:
        out["storage"] = read_storage_areas()
    except Exception as exc:  # noqa: BLE001
        out["storage"] = {"ok": False, "areas": [],
                          "error": f"{type(exc).__name__}: {exc}"}

    if ready:
        try:
            out["filter"] = read_filter()
        except Exception as exc:  # noqa: BLE001
            out["filter_error"] = f"{type(exc).__name__}: {exc}"

    if out["storage"].get("ok"):
        target = disk_target(out["storage"]["areas"],
                             (out["filter"] or {}).get("storage_id"))
        if target:
            out["target"] = {
                "id": target["id"], "name": target["name"],
                "used_percent": target["used_percent"],
                "free_percent": target["free_percent"],
            }
    return out


# ============================================================================
# 11. REGISTRASI KE FLASK
# ============================================================================
def register_auto_purge(app, page_html=None, zm_get=None, zm_delete=None):
    """Daftarkan halaman + endpoint milik tab Auto-Purge & Storage.

    Dipanggil dari app.py PALING AKHIR (setelah zm_api_get/zm_delete ada).
    Bila pemanggil tidak mengoper handler secara eksplisit, modul mengambilnya
    dari modul app saat request pertama -- lihat _handler().

    `page_html` dibiarkan sebagai parameter opsional untuk kompatibilitas,
    tetapi isinya TIDAK dipakai: halaman selalu dilayani dari disk.
    """
    import sys

    from flask import jsonify, request, send_from_directory

    module = sys.modules[app.import_name]
    _ZM["get"] = zm_get
    _ZM["delete"] = zm_delete

    def _resolve():
        if _ZM["get"] is None:
            _ZM["get"] = getattr(module, "zm_api_get", None)
        if _ZM["delete"] is None:
            _ZM["delete"] = getattr(module, "zm_delete", None)

    # Halaman dibaca dari disk tiap request (send_from_directory), sama seperti
    # halaman lain di app.py. Alasannya praktis: ./html_dashboard dipasang
    # sebagai volume, sehingga mengubah auto_purge.html cukup dengan refresh
    # browser -- tidak perlu restart container.
    @app.route("/auto-purge")
    @app.route("/auto-purge.html")
    def auto_purge_page():
        return send_from_directory(".", "auto_purge.html")

    @app.route("/api/purge/status", methods=["GET"])
    def api_purge_status():
        _resolve()
        try:
            return jsonify(status())
        except Exception as exc:  # noqa: BLE001
            return jsonify({"error": f"{type(exc).__name__}: {exc}"}), 500

    @app.route("/api/purge/settings", methods=["POST"])
    def api_purge_settings():
        _resolve()
        payload = request.get_json(silent=True) or {}
        try:
            return jsonify(save_filter(payload))
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        except LookupError as exc:
            return jsonify({"error": str(exc)}), 404
        except Exception as exc:  # noqa: BLE001
            return jsonify({"error": f"{type(exc).__name__}: {exc}"}), 500

    @app.route("/api/purge/update-disk", methods=["POST"])
    def api_purge_update_disk():
        _resolve()
        try:
            return jsonify(update_disk_space())
        except Exception as exc:  # noqa: BLE001
            return jsonify({"error": f"{type(exc).__name__}: {exc}"}), 500

    @app.route("/api/purge/run-once", methods=["POST"])
    def api_purge_run_once():
        _resolve()
        payload = request.get_json(silent=True) or {}
        if str(payload.get("confirm") or "").strip().upper() != "DELETE":
            return jsonify({"error": "Konfirmasi 'DELETE' belum dikirim."}), 400
        try:
            return jsonify(run_once(confirm=True))
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        except Exception as exc:  # noqa: BLE001
            return jsonify({"error": f"{type(exc).__name__}: {exc}"}), 500


# ============================================================================
# 12. SELF-CHECK
# ============================================================================
def _selfcheck() -> None:
    raw = ('{"sort_field":"Id","terms":[{"val":0,"attr":"Archived","op":"="},'
           '{"cnj":"and","val":95,"attr":"DiskPercent","op":">="},'
           '{"cnj":"and","obr":"0","attr":"EndDateTime","op":"IS NOT",'
           '"val":"NULL","cbr":"0"}],"limit":100,"sort_asc":1}')
    query = parse_query(raw)
    assert find_term(query["terms"], "DiskPercent")["val"] == 95
    set_disk_percent(query["terms"], free_to_used(15))
    assert find_term(query["terms"], "DiskPercent")["val"] == 85
    assert query["limit"] == 100 and query["sort_field"] == "Id"
    safety = safety_summary(query)
    assert safety["only_finished"] is True and safety["skip_archived"] is True
    assert len(query["terms"]) == 3, "term lama tidak boleh bertambah"

    # Query kosong / rusak tetap mendapat term DiskPercent.
    for source in ("", "bukan json", "[]", "null"):
        blank = parse_query(source)
        set_disk_percent(blank["terms"], 70)
        assert find_term(blank["terms"], "DiskPercent")["val"] == 70

    # Konversi dua arah harus konsisten dengan filter ZM.
    assert free_to_used(15) == 85 and used_to_free(85) == 15
    assert free_to_used(95) == 5 and used_to_free(5) == 95
    assert free_to_used(1) == 99

    # Term DiskPercent ganda tidak boleh tercipta.
    dup = parse_query(raw)
    set_disk_percent(dup["terms"], 50)
    set_disk_percent(dup["terms"], 60)
    assert len([t for t in dup["terms"] if t.get("attr") == "DiskPercent"]) == 1

    # Serialisasi bulat (parse -> dump -> parse identik) dan tanpa spasi
    # struktural -- spasi di dalam NILAI (mis. op "IS NOT") tetap diizinkan.
    dumped = dump_query(query)
    assert parse_query(dumped) == query
    assert ", " not in dumped and '": ' not in dumped
    assert '"IS NOT"' in dumped, "operator bertingkat harus utuh"

    # Validasi rentang + tipe.
    good = validate_settings({"free_storage_percent": "15",
                              "execute_interval": "60", "limit": "100",
                              "background": "1"})
    assert good["used_percent"] == 85 and good["background"] is True
    for bad in (
        {"free_storage_percent": 0, "execute_interval": 60, "limit": 100},
        {"free_storage_percent": 96, "execute_interval": 60, "limit": 100},
        {"free_storage_percent": 15, "execute_interval": 1, "limit": 100},
        {"free_storage_percent": 15, "execute_interval": 60, "limit": 0},
        {"free_storage_percent": "abc", "execute_interval": 60, "limit": 100},
        {"execute_interval": 60, "limit": 100},
    ):
        try:
            validate_settings(bad)
        except ValueError:
            continue
        raise AssertionError(f"harus ditolak: {bad}")

    # Pemilihan storage target: StorageId di Query menang, kalau tidak Id terkecil.
    areas = [{"id": 1, "name": "Default", "used_percent": 18.0},
             {"id": 2, "name": "NewStorage", "used_percent": 0.0}]
    assert disk_target(areas)["name"] == "Default"
    assert disk_target(areas, 2)["name"] == "NewStorage"
    assert disk_target(areas, 99)["name"] == "Default"
    assert disk_target([]) is None
    assert query_storage_id(
        parse_query('{"terms":[{"attr":"StorageId","val":"2"}]}')) == 2
    assert query_storage_id(parse_query("")) is None

    # Persen: angka sama dengan rumus getDiskPercent() ZM.
    assert _percent(28625039360, 155278983168) == 18.43
    assert _percent(0, 0) == 0.0
    assert _human_bytes(0) == "0 B"
    assert _human_bytes(1536) == "1.5 KB"

    print("SELF-CHECK OK: konversi persen, Query_json bulat, validasi rentang, "
          "pemilihan storage target.")


if __name__ == "__main__":
    _selfcheck()
