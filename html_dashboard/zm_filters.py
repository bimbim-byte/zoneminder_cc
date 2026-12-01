#!/usr/bin/env python3
"""zm_filters.py -- kelola SEMUA filter ZoneMinder dari dashboard (tab Filter).

==============================================================================
HUBUNGAN DENGAN zm_purge.py
==============================================================================
zm_purge.py mengurus satu filter (`PurgeWhenFull`) dengan tampilan ramah
operator: status storage, simpan ambang, jalankan sekali.

Modul ini melengkapinya menjadi pengelola filter umum:

  * daftar seluruh filter di tabel `Filters` (bukan hanya PurgeWhenFull),
  * CAKUPAN STORAGE yang bisa dipilih operator:
        - satu storage tertentu  -> term  StorageId = <id>
        - seluruh storage        -> term StorageId DIHAPUS
    Ini penting karena `Filter::tree()` / Filter.pm mengganti `DiskPercent`
    dengan pemakaian storage Id TERKECIL bila tidak ada term StorageId,
    sehingga filter bawaan mengukur storage yang salah ketika ada beberapa
    storage. Lihat catatan panjang di `apply_storage_scope()`.
  * PRATINJAU jumlah event + total ukuran + rentang waktu SEBELUM menghapus,
    dihitung langsung dari tabel `Events` memakai term filter yang sama.
  * TEMPLATE CEPAT (sisa storage 15%, retensi N hari, bersihkan semua
    storage) yang menerjemahkan bahasa operator menjadi term ZM.
  * STATUS EKSEKUSI: baris log terakhir `zmfilter` dari tabel `Logs`.

==============================================================================
YANG TIDAK DILAKUKAN MODUL INI (dan alasannya)
==============================================================================
* Tidak menghitung ulang `Events.DiskSpace`. Itu tugas filter bawaan
  `Update DiskSpace` yang dijalankan zmfilter.pl di dalam container ZM.
* Tidak mengubah `Filters.AutoDelete` dst. Modul ini hanya menyentuh
  `Query_json`, `ExecuteInterval`, `Background`.
* Tidak memakai ZM REST API untuk filter: ZM 1.38.6 tidak menyediakannya
  (GET /zm/api/filters.json -> 404, sudah diprobe).

Semua akses database lewat helper di zm_purge.py (`db_connect`,
`_query_column`, `parse_query`, `dump_query`, `find_term`, `_audit`) supaya
hanya ada satu jalur koneksi dan satu definisi Query JSON.
"""
from __future__ import annotations

import datetime
import json

from zm_purge import (
    _audit,
    _human_bytes,
    _LOCK,
    _query_column,
    db_available,
    db_connect,
    disk_target,
    dump_query,
    find_term,
    parse_query,
    read_diskspace_filter,
    read_storage_areas,
    safety_summary,
    used_to_free,
)

# Batas nilai yang diterima backend (frontend memakai angka yang sama).
FILTER_LIMITS = {
    "retention_days": (1, 3650),
    "execute_interval": (10, 86400),
    "limit": (1, 100000),
    "free_storage_percent": (1.0, 95.0),
}

# Term "SUMBER DAYA" yang mengubah arti filter menjadi "hapus event".
# `DiskPercent` khusus: nilainya diukur zmfilter dari storage tujuan.
DISK_ATTR = "DiskPercent"
STORAGE_ATTR = "StorageId"
TIME_ATTR = "StartDateTime"


# ============================================================================
# 1. NORMALISASI ID
# ============================================================================
def normalize_storage_scope(value):
    """None/"all"/"" -> None (semua storage). Angka/str angka -> int."""
    if value is None:
        return None
    if isinstance(value, bool):  # bool adalah int di Python; tolak lebih dulu
        return None
    text = str(value).strip().lower()
    if text in ("", "all", "semua", "semua-storage", "*", "any"):
        return None
    try:
        number = int(float(text))
    except (TypeError, ValueError):
        raise ValueError(
            f"Target storage '{value}' tidak dikenali. Gunakan 'all' atau Id storage."
        ) from None
    return number if number > 0 else None


def normalize_filter_id(value) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        raise ValueError("Id filter harus berupa angka.") from None
    if number <= 0:
        raise ValueError("Id filter harus lebih besar dari 0.")
    return number


# ============================================================================
# 2. CAKUPAN STORAGE PADA QUERY
# ============================================================================
def apply_storage_scope(terms: list, storage_id) -> list:
    """Terapkan (atau hapus) term `StorageId = <id>` pada daftar term filter.

    KENAPA INI PENTING -- perilaku ZoneMinder yang mudah menjebak:

    `Filter::tree()` di Filter.pm mengganti nilai `DiskPercent` saat
    mengevaluasi query: bila query TIDAK punya term `StorageId`, ZM memakai
    pemakaian disk dari storage dengan **Id terkecil** (di server ini:
    Default, Id 1). Akibatnya filter yang seharusnya menjaga NewStorage
    (Id 2) tidak pernah terpicu, karena yang diukur Default yang masih lega.

    Jadi:
        storage_id = <id>  -> pastikan ada tepat SATU term StorageId = <id>
        storage_id = None  -> HAPUS semua term StorageId (mode "seluruh
                             storage": berlaku untuk semua lokasi, dan
                             DiskPercent dihitung dari ZM_DIR_EVENTS)

    Term lain tidak disentuh, dan term baru ditaruh tepat sebelum term
    DiskPercent supaya hasil dump_query() tetap mudah dibaca/di-diff.
    """
    terms[:] = [t for t in terms if not (isinstance(t, dict)
                                         and t.get("attr") == STORAGE_ATTR)]
    if storage_id is None:
        return terms

    new_term = {"cnj": "and", "attr": STORAGE_ATTR, "op": "=",
                "val": int(storage_id)}
    index = len(terms)
    for position, term in enumerate(terms):
        if isinstance(term, dict) and term.get("attr") == DISK_ATTR:
            index = position
            break
    terms.insert(index, new_term)
    return terms


def storage_scope_label(storage_id, areas=None) -> str:
    """Teks cakupan storage untuk UI/log."""
    if storage_id is None:
        return "Seluruh Storage (semua lokasi penyimpanan)"
    for area in areas or []:
        if area.get("id") == storage_id:
            return f"{area.get('name') or 'Storage'} (Id {storage_id})"
    return f"Storage Id {storage_id}"


# ============================================================================
# 3. BACA DAFTAR FILTER
# ============================================================================
def list_filters() -> dict:
    """Seluruh baris tabel Filters, dengan hasil parse Query_json."""
    with db_connect() as conn, conn.cursor() as cursor:
        query_col = _query_column(cursor)
        cursor.execute(
            f"SELECT Id, Name, Background, AutoDelete, ExecuteInterval, "
            f"UpdateDiskSpace, `{query_col}` AS QueryJson FROM Filters "
            f"ORDER BY Id ASC"
        )
        rows = list(cursor.fetchall())

    items = []
    for row in rows:
        query = parse_query(row.get("QueryJson"))
        term = find_term(query["terms"], DISK_ATTR)
        used = None
        if term is not None:
            try:
                used = int(round(float(term.get("val"))))
            except (TypeError, ValueError):
                used = None
        storage_term = find_term(query["terms"], STORAGE_ATTR)
        try:
            storage_id = int(storage_term.get("val")) if storage_term else None
        except (TypeError, ValueError):
            storage_id = None
        items.append({
            "id": row["Id"],
            "name": row["Name"],
            "background": int(row.get("Background") or 0) == 1,
            "auto_delete": int(row.get("AutoDelete") or 0) == 1,
            "execute_interval": int(row.get("ExecuteInterval") or 60),
            "update_disk_space": int(row.get("UpdateDiskSpace") or 0) == 1,
            "deletes_events": int(row.get("AutoDelete") or 0) == 1,
            "used_percent": used,
            "free_percent": used_to_free(used) if used is not None else None,
            "storage_id": storage_id,
            "storage_scope": "all" if storage_id is None else storage_id,
            "limit": int(query.get("limit") or 100),
            "sort_field": query.get("sort_field") or "Id",
            "sort_asc": int(query.get("sort_asc", 1) or 0) == 1,
            "safety": safety_summary(query),
            "term_count": len(query["terms"]),
            "query": query,
        })
    return {"ok": True, "filters": items, "count": len(items)}


def read_filter_by_id(filter_id: int) -> dict:
    """Satu filter lengkap (dipakai pratinjau, simpan, dan UI)."""
    with db_connect() as conn, conn.cursor() as cursor:
        query_col = _query_column(cursor)
        cursor.execute(
            f"SELECT Id, Name, Background, AutoDelete, ExecuteInterval, "
            f"UpdateDiskSpace, `{query_col}` AS QueryJson FROM Filters "
            f"WHERE Id=%s LIMIT 1",
            (int(filter_id),),
        )
        row = cursor.fetchone()
    if not row:
        raise LookupError(f"Filter dengan Id {filter_id} tidak ditemukan.")
    query = parse_query(row.get("QueryJson"))
    term = find_term(query["terms"], DISK_ATTR)
    used = None
    if term is not None:
        try:
            used = int(round(float(term.get("val"))))
        except (TypeError, ValueError):
            used = None
    storage_term = find_term(query["terms"], STORAGE_ATTR)
    try:
        storage_id = int(storage_term.get("val")) if storage_term else None
    except (TypeError, ValueError):
        storage_id = None
    return {
        "id": row["Id"],
        "name": row["Name"],
        "background": int(row.get("Background") or 0) == 1,
        "auto_delete": int(row.get("AutoDelete") or 0) == 1,
        "execute_interval": int(row.get("ExecuteInterval") or 60),
        "update_disk_space": int(row.get("UpdateDiskSpace") or 0) == 1,
        "used_percent": used,
        "free_percent": used_to_free(used) if used is not None else None,
        "storage_id": storage_id,
        "limit": int(query.get("limit") or 100),
        "safety": safety_summary(query),
        "query": query,
    }


# ============================================================================
# 4. QUERY -> WHERE SQL (untuk pratinjau)
# ============================================================================
# Hanya term yang aman & relevan untuk memprediksi event yang akan dihapus
# oleh AutoDelete yang diterjemahkan. Term lain diabaikan dengan catatan,
# karena menerjemahkannya salah lebih berbahaya daripada mengakuinya.
SUPPORTED_ATTRS = {
    "Archived", "StorageId", "StartDateTime", "EndDateTime", "MonitorId",
    "Name", "DiskSpace", "Locked",
}
NUMERIC_ATTRS = {"Archived", "StorageId", "MonitorId", "DiskSpace", "Locked"}


def _term_sql(term: dict, params: list) -> str:
    attr = term.get("attr")
    op = str(term.get("op") or "=").strip().upper()
    val = term.get("val")

    if attr not in SUPPORTED_ATTRS:
        raise ValueError(attr)

    if op in ("IS", "IS NOT") and str(val).strip().upper() == "NULL":
        return f"E.`{attr}` IS {'NOT ' if 'NOT' in op else ''}NULL"

    if attr in NUMERIC_ATTRS:
        try:
            number = float(val)
        except (TypeError, ValueError):
            raise ValueError(attr) from None
        if op in ("=", "!=", ">", "<", ">=", "<="):
            params.append(int(number) if attr != "DiskSpace" else number)
            return f"E.`{attr}` {op.replace('!', '<>')} %s"
        raise ValueError(attr)

    # Kolom teks/waktu: bandingkan sebagai string tanggal agar aman dari
    # injeksi dan tetap cocok dengan format DATETIME MySQL.
    if op in ("=", "!=", ">", "<", ">=", "<="):
        params.append(str(val))
        return f"E.`{attr}` {op.replace('!', '<>')} %s"
    if op in ("LIKE", "NOT LIKE"):
        params.append(str(val))
        return f"E.`{attr}` {op} %s"
    raise ValueError(attr)


def build_where(query: dict, storage_id=None, ignored=None,
                exclude: tuple = ()) -> tuple:
    """Bangun klausa WHERE dari term filter. Mengembalikan (sql, params).

    `storage_id` meng-override cakupan storage: None berarti "seluruh
    storage" (tidak ada syarat StorageId sama sekali).

    `exclude` membuang term dengan attr tertentu. Dipakai pratinjau untuk
    menghitung "hampir cocok": mis. berapa rekaman yang TIDAK dihapus karena
    belum selesai — syarat EndDateTime harus dilepas dulu, kalau tidak
    hasilnya selalu 0 karena syaratnya saling bertentangan.
    """
    terms = query.get("terms") or []
    clauses, params = [], []

    for term in terms:
        if not isinstance(term, dict):
            continue
        attr = term.get("attr")
        if attr == DISK_ATTR:
            continue  # DiskPercent bukan sifat event; dinilai zmfilter.
        if attr == STORAGE_ATTR:
            continue  # cakupan storage ditangani di bawah (bisa dioverride)
        if attr == "Locked":
            continue  # ditangani di bawah: rekaman terkunci TIDAK PERNAH dihapus
        if attr in exclude:
            continue
        try:
            clauses.append(_term_sql(term, params))
        except ValueError:
            if ignored is not None:
                ignored.append(attr or "?")
            continue

    # Rekaman terkunci tidak pernah dihapus — baik zmfilter maupun tombol
    # "Jalankan Sekali" di halaman ini melewatinya (zm_purge._candidates()).
    # Syarat ini ditambahkan di sini, bukan dibaca dari term, supaya pratinjau
    # tidak pernah menjanjikan penghapusan yang tidak akan terjadi.
    if "Locked" not in exclude:
        clauses.append("E.`Locked` = 0")

    if storage_id is not None:
        clauses.append("E.`StorageId` = %s")
        params.append(int(storage_id))

    sql = " AND ".join(clauses) if clauses else "1=1"
    return sql, params


def preview_query(query: dict, storage_id=None, limit=None) -> dict:
    """Hitung event yang AKAN terhapus tanpa menghapus apa pun.

    Mengembalikan count, total ukuran, rentang waktu, dan jumlah event yang
    dilindungi (belum selesai / terarsip / terkunci) supaya operator melihat
    dampaknya sebelum menekan tombol hapus.
    """
    ignored = []
    where_sql, params = build_where(query, storage_id, ignored)
    limit_value = int(limit or query.get("limit") or 100)

    base = f"FROM Events E WHERE {where_sql}"
    with db_connect() as conn, conn.cursor() as cursor:
        cursor.execute(
            f"SELECT COUNT(*) AS n, COALESCE(SUM(E.DiskSpace),0) AS bytes, "
            f"MIN(E.StartDateTime) AS first_at, MAX(E.StartDateTime) AS last_at, "
            f"COALESCE(SUM(E.DiskSpace IS NULL),0) AS unknown_size {base}",
            tuple(params),
        )
        row = cursor.fetchone() or {}
        total = int(row.get("n") or 0)

        # Berapa yang benar-benar tersentuh bila dibatasi `limit`
        # (zmfilter memakai ORDER BY + LIMIT, bukan seluruh hasil). Subquery
        # dipakai supaya agregat SUM/COUNT bekerja pada himpunan yang sudah
        # dipotong LIMIT — bukan pada seluruh hasil.
        cursor.execute(
            "SELECT COUNT(*) AS n, COALESCE(SUM(t.DiskSpace),0) AS bytes FROM ("
            f"SELECT E.`DiskSpace` AS DiskSpace FROM Events E WHERE {where_sql} "
            "ORDER BY E.`Id` ASC LIMIT %s) AS t",
            tuple(params) + (limit_value,),
        )
        picked = cursor.fetchone() or {}

        # Perlindungan: rekaman yang HAMPIR cocok tetapi ditahan pengaman.
        #
        # Syarat pengaman (`EndDateTime IS NOT NULL`) harus DILEPAS dulu;
        # memakainya sekaligus `EndDateTime IS NULL` tidak akan pernah
        # menghasilkan baris dan membuat angkanya selalu 0.
        guard = {"unfinished": 0, "missing_size": 0}
        try:
            loose_sql, loose_params = build_where(query, storage_id,
                                                  exclude=("EndDateTime",))
            loose_base = f"FROM Events E WHERE {loose_sql}"
            if find_term(query.get("terms") or [], "EndDateTime") is not None:
                cursor.execute(
                    f"SELECT COUNT(*) AS n {loose_base} "
                    "AND E.`EndDateTime` IS NULL", tuple(loose_params))
                guard["unfinished"] = int((cursor.fetchone() or {}).get("n") or 0)
            cursor.execute(
                f"SELECT COUNT(*) AS n {loose_base} AND E.`DiskSpace` IS NULL",
                tuple(loose_params))
            guard["missing_size"] = int((cursor.fetchone() or {}).get("n") or 0)
        except Exception:  # noqa: BLE001
            # Angka pengaman bersifat informasi; kegagalannya tidak boleh
            # menggagalkan pratinjau utama.
            pass

    bytes_total = int(row.get("bytes") or 0)
    bytes_picked = int(picked.get("bytes") or 0)
    return {
        "ok": True,
        "matched": total,
        "matched_human": _human_bytes(bytes_total),
        "matched_bytes": bytes_total,
        "limit": limit_value,
        "will_delete": min(total, limit_value),
        "delete_bytes": bytes_picked,
        "delete_human": _human_bytes(bytes_picked),
        "unknown_size": int(row.get("unknown_size") or 0),
        "first_event": str(row.get("first_at") or "") or None,
        "last_event": str(row.get("last_at") or "") or None,
        "guard": guard,
        "history_hole": max(0, total - limit_value),
        "scope": "all" if storage_id is None else int(storage_id),
        "ignored_terms": sorted(set(ignored)),
        "where": where_sql,
    }


# ============================================================================
# 5. TEMPLATE CEPAT
# ============================================================================
# Setiap template menghasilkan daftar term BARU untuk filter. Pengaman
# (`Archived = 0`, `EndDateTime IS NOT NULL`, `Locked = 0`) selalu
# disertakan atau dipertahankan, karena operator tidak boleh kehilangan
# perlindungan itu hanya karena memilih template.
GUARD_TERMS = (
    {"cnj": "and", "val": 0, "attr": "Archived", "op": "="},
    {"cnj": "and", "obr": "0", "attr": "EndDateTime", "op": "IS NOT",
     "val": "NULL", "cbr": "0"},
    {"cnj": "and", "val": 0, "attr": "Locked", "op": "="},
)

TEMPLATES = [
    {
        "id": "keep_free",
        "label": "Jaga Sisa Storage 15% (85% terpakai)",
        "description": (
            "Rekaman tertua dihapus otomatis ketika sisa ruang kosong tinggal "
            "15%. Rekaman yang sedang direkam dan yang sudah di-archive tidak "
            "disentuh."
        ),
        "kind": "disk",
    },
    {
        "id": "keep_free_10",
        "label": "Jaga Sisa Storage 10% (90% terpakai)",
        "description": (
            "Sama seperti di atas, tetapi ruang dibiarkan lebih penuh lebih "
            "dulu — cocok untuk storage besar yang tidak ingin sering dihapus."
        ),
        "kind": "disk",
    },
    {
        "id": "retention_days",
        "label": "Retensi Berdasarkan Hari",
        "description": (
            "Hapus rekaman yang lebih tua dari N hari, tanpa menunggu disk "
            "penuh. Rekaman arsip dan yang belum selesai tetap aman."
        ),
        "kind": "retention",
    },
    {
        "id": "purge_all",
        "label": "Bersihkan Seluruh Storage (sisa 15%)",
        "description": (
            "Ambang 85% terpakai berlaku tanpa mengikat satu storage. "
            "CATATAN: tanpa term StorageId, ZoneMinder mengukur direktori "
            "events utama, bukan tiap storage terpisah."
        ),
        "kind": "disk",
        "scope_override": "all",
    },
    {
        "id": "drain_storage",
        "label": "Kosongkan Satu Storage Sampai Sisa 50%",
        "description": (
            "Hapus rekaman di storage terpilih sampai terpakai turun ke 50%. "
            "Berguna saat memindahkan rekaman ke storage baru."
        ),
        "kind": "disk",
        "used_percent": 50,
    },
]


def template_catalog() -> list:
    """Katalog template untuk dropdown UI (tanpa logika build)."""
    return [{"id": t["id"], "label": t["label"],
             "description": t["description"], "kind": t["kind"],
             "needs_days": t["kind"] == "retention"}
            for t in TEMPLATES]


def _retention_cutoff(days: int) -> str:
    moment = datetime.datetime.now() - datetime.timedelta(days=int(days))
    return moment.strftime("%Y-%m-%d %H:%M:%S")


def build_template(template_id: str, storage_id=None, days=None,
                   used_percent=None) -> dict:
    """Terjemahkan template menjadi Query_json siap simpan.

    Hasilnya SELALU memuat term pengaman; operator yang memilih template
    tidak bisa "kehilangan" perlindungan rekaman berjalan/arsip.
    """
    spec = next((t for t in TEMPLATES if t["id"] == template_id), None)
    if spec is None:
        raise ValueError(f"Template '{template_id}' tidak dikenal.")

    terms = [dict(term) for term in GUARD_TERMS]

    if spec["kind"] == "retention":
        if days in (None, ""):
            raise ValueError("Jumlah hari retensi wajib diisi.")
        try:
            days_value = int(days)
        except (TypeError, ValueError):
            raise ValueError("Jumlah hari retensi harus berupa angka.") from None
        low, high = FILTER_LIMITS["retention_days"]
        if not (low <= days_value <= high):
            raise ValueError(
                f"Retensi hari harus di antara {low} dan {high}."
            )
        terms.append({"cnj": "and", "attr": TIME_ATTR, "op": "<",
                      "val": _retention_cutoff(days_value)})
        used_value = None
    else:
        if used_percent is None:
            used_value = int(spec.get("used_percent", 85))
            if template_id == "keep_free_10":
                used_value = 90
        else:
            try:
                used_value = int(round(float(used_percent)))
            except (TypeError, ValueError):
                raise ValueError("Ambang terpakai harus berupa angka.") from None
            if not (0 <= used_value <= 100):
                raise ValueError("Ambang terpakai harus di antara 0 dan 100.")
        terms.append({"cnj": "and", "val": used_value,
                      "attr": DISK_ATTR, "op": ">="})

    scope = normalize_storage_scope(
        spec.get("scope_override") if spec.get("scope_override") else storage_id
    )
    query = {"sort_field": "Id", "terms": terms, "limit": 100, "sort_asc": 1}
    apply_storage_scope(query["terms"], scope)
    return {
        "template": template_id,
        "label": spec["label"],
        "used_percent": used_value,
        "free_percent": used_to_free(used_value) if used_value is not None else None,
        "days": int(days) if spec["kind"] == "retention" else None,
        "storage_id": scope,
        "kind": spec["kind"],
        "query": query,
    }


# ============================================================================
# 5b. PEMBUAT ATURAN PURGE (form ramah operator)
# ============================================================================
# Operator mengisi bahasa manusia: nama aturan, target storage, "sisa ruang
# kosong 15%" dan/atau "simpan 14 hari". Bagian ini menerjemahkannya menjadi
# term ZoneMinder yang benar.
#
# ---------------------------------------------------------------------------
# BATASAN NYATA ZONEMINDER: TIDAK ADA TERM "UMUR REKAMAN"
# ---------------------------------------------------------------------------
# Query_json hanya berisi perbandingan STATIS (`EndDateTime < '2026-08-01
# 10:00:00'`). Tidak ada fungsi "sekarang dikurangi N hari" yang dihitung
# ulang oleh zmfilter saat filter berjalan. Kalau dashboard menulis tanggal
# potong sekali lalu diam, aturan retensi akan berhenti bekerja (tanggalnya
# basi) dan operator mengira rekaman lama dihapus padahal tidak.
#
# Karena itu ADA DUA pemicu dengan sifat berbeda, dan keduanya jujur:
#
#   free_storage  -> murni term ZM `DiskPercent >= (100 - free)`. Batas
#                    dihitung oleh zmfilter sendiri memakai pemakaian disk
#                    storage yang diukur (lihat apply_storage_scope()).
#   retention     -> dikerjakan oleh scheduler dashboard: tanggal potong
#                    ditulis ULANG sebagai term `EndDateTime < sekarang-N hari`
#                    lalu event yang cocok dihapus lewat
#                    Event::delete() (endpoint events/<id>.json).
#                    Tanggal di Query_json ikut diperbarui setiap kali
#                    aturan disimpan / dijalankan, sehingga isi database
#                    selalu mencerminkan aturan yang berlaku.
#
# Minimal satu pemicu wajib aktif. Dua-duanya boleh aktif bersamaan: ZM tetap
# menangani ambang kapasitas, scheduler dashboard menangani umur rekaman.
RULE_TERM_ORDER = (DISK_ATTR, TIME_ATTR, STORAGE_ATTR)
# Strategi retensi TIDAK bisa disimpan di `Filters.Query_json`: kolom itu
# hanya berisi kriteria yang dipahami ZoneMinder, dan menambah kunci asing di
# sana berarti menebak perilaku Filter.pm. Karena itu strategi disimpan di
# sidecar milik dashboard (data/), yang sudah dimount dan writable.
RULE_META_FILE = "filter_rule_meta.json"

# Selisih maksimum (detik) antara tanggal potong tersimpan dan yang dihitung
# ulang sebelum dianggap "basi". Satu hari = 86400; nilai ini sengaja jauh
# lebih kecil agar pergeseran satu hari tetap disegarkan.
REFRESH_TOLERANCE_SECONDS = 600


def _meta_path():
    import zm_purge
    return zm_purge.DATA_DIR / RULE_META_FILE


def read_rule_meta() -> dict:
    path = _meta_path()
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError:
        return {}
    try:
        data = json.loads(raw)
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def write_rule_meta(filter_id, **fields) -> bool:
    """Tulis sidecar strategi. False = gagal, dan itu HARUS dilaporkan.

    Kegagalan menulis sidecar tidak boleh menggagalkan penyimpanan aturan
    (kriteria di database sudah tersimpan), tetapi tidak boleh pula disembunyikan:
    aturan berstrategi "zoneminder" yang sidecar-nya gagal ditulis akan
    tanggalnya disegarkan otomatis -- kebalikan dari pilihan operator.
    """
    meta = read_rule_meta()
    entry = dict(meta.get(str(int(filter_id))) or {})
    entry.update(fields)
    entry["updated_at"] = datetime.datetime.now().isoformat(timespec="seconds")
    meta[str(int(filter_id))] = entry
    path = _meta_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(meta, ensure_ascii=False, indent=2),
                        encoding="utf-8")
        return True
    except OSError:
        return False


def drop_rule_meta(filter_id) -> None:
    meta = read_rule_meta()
    if meta.pop(str(int(filter_id)), None) is None:
        return
    try:
        _meta_path().write_text(json.dumps(meta, ensure_ascii=False, indent=2),
                                encoding="utf-8")
    except OSError:
        pass


def rule_strategy(filter_id) -> str:
    entry = read_rule_meta().get(str(int(filter_id))) or {}
    value = str(entry.get("strategy") or "dashboard")
    return value if value in {item["id"] for item in RETENTION_STRATEGIES} \
        else "dashboard"


RETENTION_STRATEGIES = (
    {"id": "dashboard", "label": "Dijalankan dashboard (disarankan)",
     "description": "Dashboard memperbarui tanggal potong otomatis lalu "
                    "menghapus rekaman yang lebih tua dari jumlah hari yang "
                    "dipilih. Tidak pernah basi."},
    {"id": "zoneminder", "label": "Murni term ZoneMinder",
     "description": "Tanggal potong dibekukan di Query_json; ZoneMinder ikut "
                    "menghapus, tetapi tanggalnya harus disegarkan lewat "
                    "tombol Simpan. Jangan dipilih bila tidak yakin."},
)


def retention_cutoff(days) -> str:
    """Batas waktu absolut untuk 'N hari terakhir' (format DATETIME MySQL).

    Rentang di sini TIDAK divalidasi ketat: fungsi ini juga dipakai untuk
    mencerminkan nilai yang SUDAH tersimpan di database (bisa lebih dari 3650
    hari pada filter lama). Validasi isian operator dilakukan di build_rule()
    lewat _int_in_range().
    """
    try:
        days_value = int(float(days))
    except (TypeError, ValueError):
        raise ValueError("Jumlah hari retensi harus berupa angka.") from None
    if days_value < 1:
        raise ValueError("Jumlah hari retensi harus lebih dari 0.")
    return _retention_cutoff(days_value)


def parse_retention_days(query: dict):
    """Ambil N hari dari term `StartDateTime < <tanggal>` (bila ada).

    Term filter tidak menyimpan jumlah hari -- hanya tanggal potong. Jadi
    jumlah hari dihitung mundur dari selisih tanggal potong ke hari ini.
    Ini yang membuat form bisa "memuat ulang" aturan yang sudah tersimpan
    tanpa operator harus mengingat angkanya.
    """
    term = find_term(query.get("terms") or [], TIME_ATTR)
    if not term:
        return None
    if str(term.get("op") or "").upper().strip() not in ("<", "<="):
        return None
    raw = str(term.get("val") or "").strip()
    moment = None
    for shape, size in (("%Y-%m-%d %H:%M:%S", 19), ("%Y-%m-%d", 10)):
        try:
            moment = datetime.datetime.strptime(raw[:size], shape)
            break
        except ValueError:
            continue
    if moment is None:
        return None
    delta = datetime.datetime.now() - moment
    days = int(round(delta.total_seconds() / 86400.0))
    return max(1, days)


def normalize_rule_name(value, required=True) -> str:
    text = " ".join(str(value or "").split())
    if not text:
        if required:
            raise ValueError(
                "Nama aturan purge wajib diisi, misalnya 'Purge NewStorage 15%'."
            )
        return ""
    if len(text) > 64:
        raise ValueError("Nama aturan maksimal 64 karakter.")
    return text


def _name_taken(name: str, exclude_id=None) -> bool:
    listing = list_filters()
    for item in listing["filters"]:
        if exclude_id is not None and int(item["id"]) == int(exclude_id):
            continue
        if item["name"].strip().lower() == name.strip().lower():
            return True
    return False


def build_rule(name, storage_scope=None, free_pct_enabled=False, free_pct=15,
               retention_enabled=False, retention_days=None,
               retention_strategy="dashboard", background=True, interval=60,
               limit=100) -> dict:
    """Susun Query_json aturan purge dari isian form (tanpa menyentuh DB).

    Aturan yang dihasilkan SELALU membawa term pengaman: hanya rekaman yang
    sudah selesai (`EndDateTime IS NOT NULL`), belum di-archive
    (`Archived = 0`), dan tidak dikunci (`Locked = 0`).
    """
    rule_name = normalize_rule_name(name)

    free_on = str(free_pct_enabled).strip().lower() in {"1", "true", "on", "yes"}
    ret_on = str(retention_enabled).strip().lower() in {
        "1", "true", "on", "yes"}
    if not free_on and not ret_on:
        raise ValueError(
            "Pilih minimal satu pemicu purge: sisa ruang kosong, masa "
            "penyimpanan (hari), atau keduanya."
        )

    terms = [dict(term) for term in GUARD_TERMS]

    used_value = None
    free_value = None
    if free_on:
        try:
            free_value = float(free_pct if free_pct not in (None, "") else 15)
        except (TypeError, ValueError):
            raise ValueError("Sisa ruang kosong harus berupa angka.") from None
        low, high = FILTER_LIMITS["free_storage_percent"]
        if not (low <= free_value <= high):
            raise ValueError(
                f"Sisa ruang kosong harus di antara {low:g} dan {high:g} persen."
            )
        used_value = int(round(100.0 - free_value))
        terms.append({"cnj": "and", "val": used_value, "attr": DISK_ATTR,
                      "op": ">="})

    days_value = None
    strategy = str(retention_strategy or "dashboard").strip().lower()
    if strategy not in {item["id"] for item in RETENTION_STRATEGIES}:
        strategy = "dashboard"
    if ret_on:
        if retention_days in (None, ""):
            raise ValueError(
                "Jumlah hari penyimpanan wajib diisi bila pemicu masa "
                "penyimpanan diaktifkan (contoh: 14)."
            )
        days_value = _int_in_range(retention_days, "retention_days")
        terms.append({"cnj": "and", "attr": TIME_ATTR, "op": "<",
                      "val": retention_cutoff(days_value)})

    scope = normalize_storage_scope(storage_scope)
    limit_value = _int_in_range(limit, "limit")
    interval_value = _int_in_range(interval, "execute_interval")
    background_value = str(background).strip().lower() in {
        "1", "true", "on", "yes"}

    query = {
        "sort_field": "Id",
        "terms": terms,
        "limit": limit_value,
        "sort_asc": 1,
    }
    apply_storage_scope(query["terms"], scope)

    return {
        "ok": True,
        "name": rule_name,
        "triggers": {
            "free_storage": free_on,
            "retention": ret_on,
        },
        "free_percent": free_value,
        "used_percent": used_value,
        "retention_days": days_value,
        # Strategi hanya bermakna bila pemicu retensi aktif; saat tidak aktif
        # nilainya None supaya tidak terbaca sebagai pilihan yang tersimpan.
        "retention_strategy": strategy if ret_on else None,
        "retention_cutoff": retention_cutoff(days_value) if ret_on else None,
        "storage_id": scope,
        "limit": limit_value,
        "execute_interval": interval_value,
        "background": background_value,
        "query": query,
    }


def describe_rule(built: dict) -> list:
    """Kalimat penjelasan aturan untuk ditampilkan ke operator."""
    lines = []
    if built["triggers"]["free_storage"]:
        lines.append(
            f"Hapus rekaman paling lama saat sisa ruang kosong storage tinggal "
            f"{built['free_percent']:g}% "
            f"(setara {built['used_percent']}% terpakai)."
        )
    if built["triggers"]["retention"]:
        lines.append(
            f"Hapus rekaman yang lebih tua dari {built['retention_days']} hari "
            f"(batas waktu {built['retention_cutoff']})."
        )
    lines.append(
        "Rekaman yang masih berjalan, yang sudah di-archive, dan yang dikunci "
        "tidak pernah dihapus."
    )
    lines.append(
        f"Maksimal {built['limit']} rekaman per siklus, dievaluasi tiap "
        f"{built['execute_interval']} detik."
    )
    return lines


def _write_rule(filter_id, built: dict) -> int:
    """Tulis aturan ke tabel Filters. filter_id None -> buat filter baru."""
    with _LOCK:
        with db_connect() as conn:
            with conn.cursor() as cursor:
                query_col = _query_column(cursor)
                if filter_id is None:
                    cursor.execute(
                        f"INSERT INTO Filters (Name, UserId, `{query_col}`, "
                        f"AutoDelete, Background, ExecuteInterval, "
                        f"UpdateDiskSpace) VALUES (%s,%s,%s,1,%s,%s,0)",
                        (built["name"], 1, dump_query(built["query"]),
                         1 if built["background"] else 0,
                         int(built["execute_interval"])),
                    )
                    new_id = int(cursor.lastrowid)
                else:
                    new_id = int(filter_id)
                    cursor.execute(
                        f"UPDATE Filters SET Name=%s, `{query_col}`=%s, "
                        f"AutoDelete=1, Background=%s, ExecuteInterval=%s "
                        f"WHERE Id=%s",
                        (built["name"], dump_query(built["query"]),
                         1 if built["background"] else 0,
                         int(built["execute_interval"]), new_id),
                    )
            conn.commit()
    return new_id


def save_rule(payload: dict) -> dict:
    """Simpan (atau buat) aturan purge dari isian form."""
    raw_id = payload.get("filter_id")
    filter_id = None
    if raw_id not in (None, "", "new", 0, "0"):
        filter_id = normalize_filter_id(raw_id)
        read_filter_by_id(filter_id)  # LookupError bila tidak ada

    built = build_rule(
        payload.get("name"),
        payload.get("storage_scope", payload.get("storage_id")),
        payload.get("free_pct_enabled", payload.get("use_free_space")),
        payload.get("free_pct", payload.get("free_storage_percent", 15)),
        payload.get("retention_enabled", payload.get("use_retention")),
        payload.get("retention_days", payload.get("days")),
        payload.get("retention_strategy", "dashboard"),
        payload.get("background", True),
        payload.get("execute_interval", payload.get("interval", 60)),
        payload.get("limit", 100),
    )
    if _name_taken(built["name"], filter_id):
        raise ValueError(
            f"Sudah ada filter bernama '{built['name']}'. Pakai nama lain agar "
            "operator tidak tertukar saat membaca log."
        )

    new_id = _write_rule(filter_id, built)
    # Strategi retensi disimpan di sidecar dashboard, bukan di Query_json,
    # supaya tidak ada kunci asing yang dibaca ZoneMinder.
    meta_ok = write_rule_meta(new_id, strategy=built["retention_strategy"],
                              name=built["name"],
                              triggers=built["triggers"])
    warnings = []
    if not meta_ok:
        warnings.append(
            "Aturan tersimpan, tetapi catatan strategi retensi gagal ditulis ke "
            f"'{RULE_META_FILE}'. Akibatnya tanggal potong retensi akan "
            "diperbarui otomatis walaupun Anda memilih 'Murni term ZoneMinder'."
        )
    _audit({"action": "save_rule", "filter_id": new_id,
            "filter_name": built["name"], "triggers": built["triggers"],
            "free_percent": built["free_percent"],
            "used_percent": built["used_percent"],
            "retention_days": built["retention_days"],
            "retention_strategy": built["retention_strategy"],
            "storage_id": built["storage_id"], "limit": built["limit"],
            "execute_interval": built["execute_interval"],
            "created": filter_id is None})

    fresh = read_filter_by_id(new_id)
    return {
        "ok": True,
        "created": filter_id is None,
        "filter_id": new_id,
        "name": built["name"],
        "triggers": built["triggers"],
        "free_percent": built["free_percent"],
        "used_percent": built["used_percent"],
        "retention_days": built["retention_days"],
        "retention_strategy": built["retention_strategy"],
        "storage_id": built["storage_id"],
        "limit": built["limit"],
        "execute_interval": built["execute_interval"],
        "background": built["background"],
        "explanation": describe_rule(built),
        "warnings": warnings,
        "filter": fresh,
    }


def refresh_retention(filter_id) -> dict:
    """Tulis ulang tanggal potong retensi (dipanggil scheduler / saat jalan).

    Lihat catatan panjang di bagian 5b: ZoneMinder TIDAK menghitung umur
    rekaman sendiri, jadi tanggal potong harus disegarkan dari luar container.
    """
    filter_id = normalize_filter_id(filter_id)
    state = read_filter_by_id(filter_id)
    days = parse_retention_days(state["query"])
    if days is None:
        return {"ok": True, "refreshed": False, "filter_id": filter_id,
                "message": "Filter ini tidak memakai pemicu masa penyimpanan."}
    if rule_strategy(filter_id) == "zoneminder":
        # Operator memilih tanggal BEKU. Menyegarkannya diam-diam akan
        # meniadakan pilihannya, jadi permintaan ini dihormati dan dilaporkan.
        return {"ok": True, "refreshed": False, "filter_id": filter_id,
                "days": days, "strategy": "zoneminder",
                "message": (
                    "Aturan ini memakai strategi 'Murni term ZoneMinder', jadi "
                    "tanggal potong TIDAK disegarkan otomatis. Simpan ulang "
                    "aturan bila ingin tanggal baru."
                )}
    term = find_term(state["query"]["terms"], TIME_ATTR)
    cutoff = retention_cutoff(days)
    stored = str(term.get("val") or "").strip()

    # Toleransi: halaman memanggil ini setiap kali dibuka. Tanpa toleransi,
    # setiap reload menggeser tanggal beberapa detik lalu MENULIS ulang baris
    # `Filters` dan menambah entri audit -- perubahan yang tidak berarti bagi
    # operator. Selisih di bawah RERESH_TOLERANCE_SECONDS dianggap mutakhir
    # (jumlah hari dibulatkan, jadi toleransi ini tidak mengubah arti aturan).
    try:
        selisih = abs((datetime.datetime.strptime(stored[:19],
                                                 "%Y-%m-%d %H:%M:%S")
                       - datetime.datetime.strptime(cutoff[:19],
                                                   "%Y-%m-%d %H:%M:%S")
                       ).total_seconds())
    except ValueError:
        selisih = None
    if selisih is not None and selisih <= REFRESH_TOLERANCE_SECONDS:
        return {"ok": True, "refreshed": False, "filter_id": filter_id,
                "days": days, "cutoff": cutoff,
                "message": "Tanggal potong sudah yang terbaru."}
    term["val"] = cutoff
    term.setdefault("op", "<")
    term.setdefault("cnj", "and")
    with _LOCK:
        with db_connect() as conn:
            with conn.cursor() as cursor:
                query_col = _query_column(cursor)
                cursor.execute(
                    f"UPDATE Filters SET `{query_col}`=%s WHERE Id=%s",
                    (dump_query(state["query"]), filter_id),
                )
            conn.commit()
    _audit({"action": "refresh_retention", "filter_id": filter_id,
            "days": days, "cutoff": cutoff})
    return {"ok": True, "refreshed": True, "filter_id": filter_id,
            "days": days, "cutoff": cutoff,
            "message": f"Batas umur rekaman diperbarui ke {cutoff}."}


def delete_rule(filter_id) -> dict:
    """Hapus SATU filter. Bukan penghapusan rekaman, hanya definisi filternya."""
    filter_id = normalize_filter_id(filter_id)
    state = read_filter_by_id(filter_id)
    with _LOCK:
        with db_connect() as conn:
            with conn.cursor() as cursor:
                cursor.execute("DELETE FROM Filters WHERE Id=%s", (filter_id,))
            conn.commit()
    drop_rule_meta(filter_id)
    _audit({"action": "delete_rule", "filter_id": filter_id,
            "filter_name": state["name"]})
    return {"ok": True, "filter_id": filter_id, "name": state["name"],
            "message": f"Filter '{state['name']}' dihapus. Rekaman tidak "
                       "disentuh; hanya definisi filternya yang dibuang."}


def rule_from_filter(state: dict) -> dict:
    """Kebalikannya: baca filter tersimpan menjadi isian form."""
    query = state["query"]
    disk = find_term(query["terms"], DISK_ATTR)
    used = None
    if disk is not None:
        try:
            used = int(round(float(disk.get("val"))))
        except (TypeError, ValueError):
            used = None
    days = parse_retention_days(query)
    return {
        "name": state["name"],
        "storage_scope": "all" if state.get("storage_id") is None
                         else int(state["storage_id"]),
        "free_pct_enabled": used is not None,
        "free_pct": used_to_free(used) if used is not None else 15,
        "used_pct": used,
        "retention_enabled": days is not None,
        "retention_days": days,
        "retention_strategy": rule_strategy(state["id"]),
        "background": state.get("background", True),
        "execute_interval": state.get("execute_interval", 60),
        "limit": state.get("limit", 100),
    }


# ============================================================================
# 6. SIMPAN
# ============================================================================
def _int_in_range(value, key: str) -> int:
    low, high = FILTER_LIMITS[key]
    try:
        number = int(value)
    except (TypeError, ValueError):
        raise ValueError(f"Nilai '{key}' harus berupa angka.") from None
    if not (low <= number <= high):
        raise ValueError(f"Nilai '{key}' harus di antara {low} dan {high}.")
    return number


def save_filter_settings(payload: dict) -> dict:
    """Simpan perubahan filter: cakupan storage, ambang, limit, jadwal.

    Yang diubah hanya bagian yang memang dikirim. Tanpa `storage_scope`,
    cakupan storage filter TIDAK disentuh (supaya menyimpan limit tidak
    diam-diam mengubah target).
    """
    filter_id = normalize_filter_id(payload.get("filter_id"))
    state = read_filter_by_id(filter_id)
    query = state["query"]

    changed = {}

    if "storage_scope" in payload:
        scope = normalize_storage_scope(payload.get("storage_scope"))
        with_scoped = apply_storage_scope(query["terms"], scope)
        changed["storage_id"] = scope
        changed["storage_scope"] = "all" if scope is None else scope

    if payload.get("used_percent") not in (None, ""):
        try:
            used = int(round(float(payload["used_percent"])))
        except (TypeError, ValueError):
            raise ValueError("Ambang terpakai harus berupa angka.") from None
        if not (0 <= used <= 100):
            raise ValueError("Ambang terpakai harus di antara 0 dan 100.")
        term = find_term(query["terms"], DISK_ATTR)
        if term is None:
            query["terms"].append({"cnj": "and", "val": used,
                                   "attr": DISK_ATTR, "op": ">="})
        else:
            term["val"] = used
            term.setdefault("op", ">=")
            term.setdefault("cnj", "and")
        changed["used_percent"] = used
        changed["free_percent"] = used_to_free(used)

    if payload.get("free_percent") not in (None, "") and "used_percent" not in changed:
        try:
            free = float(payload["free_percent"])
        except (TypeError, ValueError):
            raise ValueError("Sisa storage harus berupa angka.") from None
        low, high = FILTER_LIMITS["free_storage_percent"]
        if not (low <= free <= high):
            raise ValueError(f"Sisa storage harus di antara {low:g} dan {high:g}.")
        used = int(round(100.0 - free))
        term = find_term(query["terms"], DISK_ATTR)
        if term is None:
            query["terms"].append({"cnj": "and", "val": used,
                                   "attr": DISK_ATTR, "op": ">="})
        else:
            term["val"] = used
        changed["used_percent"] = used
        changed["free_percent"] = round(100.0 - used, 2)

    limit_value = None
    if payload.get("limit") not in (None, ""):
        limit_value = _int_in_range(payload["limit"], "limit")
        query["limit"] = limit_value
        changed["limit"] = limit_value

    interval = state["execute_interval"]
    if payload.get("execute_interval") not in (None, ""):
        interval = _int_in_range(payload["execute_interval"], "execute_interval")
        changed["execute_interval"] = interval

    background = state["background"]
    if payload.get("background") is not None:
        background = str(payload["background"]).strip().lower() in {
            "1", "true", "on", "yes"
        }
        changed["background"] = background

    if not changed:
        raise ValueError("Tidak ada perubahan yang dikirim.")

    with _LOCK:
        with db_connect() as conn:
            with conn.cursor() as cursor:
                query_col = _query_column(cursor)
                cursor.execute(
                    f"UPDATE Filters SET `{query_col}`=%s, ExecuteInterval=%s, "
                    f"Background=%s WHERE Id=%s",
                    (dump_query(query), int(interval),
                     1 if background else 0, filter_id),
                )
            conn.commit()

    _audit({"action": "save_filter", "filter_id": filter_id,
            "filter_name": state["name"], "changed": changed})

    fresh = read_filter_by_id(filter_id)
    return {"ok": True, "filter": fresh, "changed": changed}


def apply_template(payload: dict) -> dict:
    """Bangun template lalu simpan langsung ke filter yang dipilih."""
    filter_id = normalize_filter_id(payload.get("filter_id"))
    built = build_template(
        str(payload.get("template") or "").strip(),
        normalize_storage_scope(payload.get("storage_scope")),
        payload.get("days"),
        payload.get("used_percent"),
    )
    with _LOCK:
        with db_connect() as conn:
            with conn.cursor() as cursor:
                query_col = _query_column(cursor)
                cursor.execute(
                    f"UPDATE Filters SET `{query_col}`=%s WHERE Id=%s",
                    (dump_query(built["query"]), filter_id),
                )
            conn.commit()
    _audit({"action": "apply_template", "filter_id": filter_id,
            "template": built["template"], "storage_id": built["storage_id"],
            "used_percent": built["used_percent"], "days": built["days"]})
    built["filter"] = read_filter_by_id(filter_id)
    built["ok"] = True
    return built


# ============================================================================
# 7. STATUS EKSEKUSI (log zmfilter)
# ============================================================================
# zmfilter.pl menulis ke tabel `Logs` dengan Component "zmfilter" (dan
# "web_php" bila filter dijalankan tombol "Run" di konsol ZM). Komponen ini
# dipakai untuk menunjukkan apakah filter benar-benar dijalankan server.
FILTER_COMPONENTS = ("zmfilter", "zmaudit", "web_php")


def read_filter_logs(limit: int = 12, filter_name: str | None = None) -> dict:
    """Baris log terakhir yang menyebut nama filter."""
    limit = max(1, min(int(limit or 12), 100))
    placeholders = ",".join(["%s"] * len(FILTER_COMPONENTS))
    try:
        with db_connect() as conn, conn.cursor() as cursor:
            params = list(FILTER_COMPONENTS)
            sql = (
                "SELECT Id, TimeKey, Component, Level, Code, Message, File, Line "
                f"FROM Logs WHERE Component IN ({placeholders})"
            )
            if filter_name:
                sql += " AND Message LIKE %s"
                params.append(f"%{filter_name}%")
            sql += " ORDER BY Id DESC LIMIT %s"
            params.append(limit)
            cursor.execute(sql, tuple(params))
            rows = list(cursor.fetchall())
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "rows": [],
                "error": f"{type(exc).__name__}: {exc}"}

    out = []
    for row in rows:
        stamp = row.get("TimeKey")
        try:
            at = datetime.datetime.fromtimestamp(float(stamp)).isoformat(
                timespec="seconds")
        except (TypeError, ValueError):
            at = ""
        out.append({
            "id": row.get("Id"),
            "at": at,
            "component": row.get("Component"),
            "level": int(row.get("Level") or 0),
            "code": (row.get("Code") or "").strip(),
            "message": (row.get("Message") or "").strip(),
        })
    return {"ok": True, "rows": out, "count": len(out)}


# ============================================================================
# 8. STATUS GABUNGAN UNTUK HALAMAN FILTER
# ============================================================================
def status(filter_id=None) -> dict:
    """Satu payload untuk seluruh tab Filter."""
    ready, message = db_available()
    out = {
        "db": {"available": ready, "message": message},
        "storage": {"ok": False, "areas": [], "error": message},
        "filters": [],
        "filter": None,
        "filter_error": None,
        "updater": {"ok": False},
        "logs": {"ok": False, "rows": []},
        "templates": template_catalog(),
        "retention_strategies": [dict(item) for item in RETENTION_STRATEGIES],
        "limits": FILTER_LIMITS,
        "rule": None,
    }

    try:
        out["storage"] = read_storage_areas()
        # Kunci `error` selalu ada (None saat sukses) supaya halaman bisa
        # menuliskan alasannya tanpa membedakan dua bentuk payload.
        out["storage"].setdefault("error", None)
    except Exception as exc:  # noqa: BLE001
        out["storage"] = {"ok": False, "areas": [],
                          "error": f"{type(exc).__name__}: {exc}"}

    if not ready:
        return out

    try:
        listing = list_filters()
        out["filters"] = listing["filters"]
    except Exception as exc:  # noqa: BLE001
        out["filter_error"] = f"{type(exc).__name__}: {exc}"

    target_id = filter_id
    if target_id in (None, ""):
        # Default: filter pertama di database (biasanya PurgeWhenFull).
        target_id = out["filters"][0]["id"] if out["filters"] else None
    if target_id is not None:
        try:
            state = read_filter_by_id(int(target_id))
            areas = out["storage"].get("areas") or []
            measured = disk_target(areas, state.get("storage_id"))
            state["scope_label"] = storage_scope_label(
                state.get("storage_id"), areas)
            state["measured_storage"] = (
                {"id": measured["id"], "name": measured["name"],
                 "used_percent": measured["used_percent"],
                 "free_percent": measured["free_percent"]}
                if measured else None
            )
            out["filter"] = state
            out["rule"] = rule_from_filter(state)
            # Tanggal potong retensi dibekukan di Query_json (ZoneMinder tidak
            # punya term "umur rekaman"). Karena itu setiap kali halaman
            # dibuka, tanggal itu disegarkan agar aturan tidak pernah basi.
            try:
                fresh = refresh_retention(state["id"])
                if fresh.get("refreshed"):
                    state = read_filter_by_id(state["id"])
                    out["filter"] = state
                    out["rule"] = rule_from_filter(state)
                    out["filter"]["retention_refreshed"] = fresh.get("message")
            except Exception:  # noqa: BLE001
                # Penyegaran tanggal tidak boleh menggagalkan halaman.
                pass
            out["logs"] = read_filter_logs(filter_name=state["name"])
        except Exception as exc:  # noqa: BLE001
            out["filter_error"] = f"{type(exc).__name__}: {exc}"

    try:
        out["updater"] = read_diskspace_filter()
    except Exception:  # noqa: BLE001
        out["updater"] = {"ok": False}

    return out


# ============================================================================
# 9. REGISTRASI FLASK
# ============================================================================
def register_filter_routes(app, page="filters.html"):
    """Daftarkan halaman /filter + endpoint /api/filters/*.

    Dipanggil dari app.py SETELAH register_auto_purge(), karena modul ini
    memakai helper zm_purge.py yang handler ZM-nya sudah terpasang di sana.
    """
    from flask import jsonify, request, send_from_directory

    import zm_purge  # noqa: F401  (dipakai handler run-once & update-disk)

    def _page():
        return send_from_directory(".", page)

    app.route("/filter", endpoint="filter_page")(_page)
    app.route("/filter.html", endpoint="filter_page_html")(_page)

    def _wrap(func):
        def inner():
            try:
                return jsonify(func())
            except ValueError as exc:
                return jsonify({"ok": False, "error": str(exc)}), 400
            except LookupError as exc:
                return jsonify({"ok": False, "error": str(exc)}), 404
            except Exception as exc:  # noqa: BLE001
                return jsonify({"ok": False,
                                "error": f"{type(exc).__name__}: {exc}"}), 500
        return inner

    @app.route("/api/filters/list", methods=["GET"])
    def api_filters_list():
        return _wrap(lambda: list_filters())()

    @app.route("/api/filters/status", methods=["GET"])
    def api_filters_status():
        filter_id = request.args.get("filter_id")
        return _wrap(lambda: status(filter_id))()

    @app.route("/api/filters/preview", methods=["POST"])
    def api_filters_preview():
        def work():
            body = request.get_json(silent=True) or {}
            filter_id = body.get("filter_id")
            template_id = str(body.get("template") or "").strip()
            if filter_id in (None, "") and not template_id:
                raise ValueError("filter_id atau template wajib dikirim.")
            scope_sent = "storage_scope" in body
            scope = (normalize_storage_scope(body["storage_scope"])
                     if scope_sent else None)

            if template_id:
                built = build_template(template_id, scope,
                                       body.get("days"),
                                       body.get("used_percent"))
                query = built["query"]
                effective_scope = built["storage_id"]
                label = built["label"]
            else:
                state = read_filter_by_id(normalize_filter_id(filter_id))
                query = state["query"]
                effective_scope = scope if scope_sent else state.get("storage_id")
                label = state["name"]

            result = preview_query(query, effective_scope,
                                   body.get("limit") or query.get("limit"))
            result["filter_id"] = filter_id
            result["filter_label"] = label
            result["template"] = template_id or None
            result["storage_scope_label"] = storage_scope_label(
                effective_scope, (read_storage_areas() or {}).get("areas") or [])
            result["safety"] = safety_summary(query)
            return result

        return _wrap(work)()

    @app.route("/api/filters/save", methods=["POST"])
    def api_filters_save():
        body = request.get_json(silent=True) or {}
        return _wrap(lambda: save_filter_settings(body))()

    @app.route("/api/filters/template", methods=["POST"])
    def api_filters_template():
        body = request.get_json(silent=True) or {}
        return _wrap(lambda: apply_template(body))()

    @app.route("/api/filters/run-once", methods=["POST"])
    def api_filters_run_once():
        body = request.get_json(silent=True) or {}
        if str(body.get("confirm") or "").strip().upper() != "DELETE":
            return jsonify({
                "ok": False,
                "error": "Konfirmasi 'DELETE' belum dikirim. "
                         "Pratinjau target terlebih dahulu.",
            }), 400

        def work():
            filter_id = body.get("filter_id")
            rule_payload = ("free_pct_enabled" in body or "retention_enabled" in body
                            or "retention_days" in body)
            if rule_payload:
                # Halaman ini menampilkan pratinjau dari ISIAN FORM, jadi yang
                # dieksekusi harus isian yang sama. Tanpa penyimpanan ini,
                # operator melihat "sisa 30%" di modal tetapi yang berjalan
                # adalah aturan lama (mis. 15%) -- perbedaan yang berbahaya.
                saved = save_rule(body)
                filter_id = saved["filter_id"]
                result = run_rule_once(filter_id, confirm=True)
                result["saved_before_run"] = True
                result["saved_name"] = saved["name"]
                result["warnings"] = (saved.get("warnings") or []) + \
                    (result.get("warnings") or [])
                return result

            if filter_id in (None, ""):
                filter_id = zm_purge.read_filter()["id"]
            if "storage_scope" in body:
                # Cakupan storage menentukan KAPAN pemicu kapasitas terpicu
                # (DiskPercent diukur dari storage terpilih), jadi simpan dulu
                # agar eksekusi memakai angka yang sama dengan yang dilihat
                # operator di form.
                save_filter_settings({"filter_id": filter_id,
                                      "storage_scope": body["storage_scope"]})
            return run_rule_once(filter_id, confirm=True)

        return _wrap(work)()

    @app.route("/api/filters/update-disk", methods=["POST"])
    def api_filters_update_disk():
        return _wrap(zm_purge.update_disk_space)

    @app.route("/api/filters/logs", methods=["GET"])
    def api_filters_logs():
        limit = request.args.get("limit") or 12
        name = request.args.get("name")
        return _wrap(lambda: read_filter_logs(limit, name))()

    # ------------------------------------------------------------------
    # Aturan purge ramah operator (form sederhana)
    # ------------------------------------------------------------------
    @app.route("/api/filters/rule", methods=["POST"])
    def api_filters_rule():
        """Susun aturan dari isian form TANPA menyimpan ke database."""
        def work():
            body = request.get_json(silent=True) or {}
            built = build_rule(
                body.get("name"),
                body.get("storage_scope", body.get("storage_id")),
                body.get("free_pct_enabled", body.get("use_free_space")),
                body.get("free_pct", body.get("free_storage_percent", 15)),
                body.get("retention_enabled", body.get("use_retention")),
                body.get("retention_days", body.get("days")),
                body.get("retention_strategy", "dashboard"),
                body.get("background", True),
                body.get("execute_interval", body.get("interval", 60)),
                body.get("limit", 100),
            )
            areas = (read_storage_areas() or {}).get("areas") or []
            measured = disk_target(areas, built["storage_id"])
            built["storage_scope_label"] = storage_scope_label(
                built["storage_id"], areas)
            built["measured_storage"] = (
                None if measured is None else
                {"id": measured["id"], "name": measured["name"],
                 "used_percent": measured["used_percent"],
                 "free_percent": measured["free_percent"]}
            )
            built["explanation"] = describe_rule(built)
            built["safety"] = safety_summary(built["query"])
            return built

        return _wrap(work)()

    @app.route("/api/filters/rule/save", methods=["POST"])
    def api_filters_rule_save():
        body = request.get_json(silent=True) or {}
        return _wrap(lambda: save_rule(body))()

    @app.route("/api/filters/rule/delete", methods=["POST"])
    def api_filters_rule_delete():
        body = request.get_json(silent=True) or {}
        if str(body.get("confirm") or "").strip().upper() != "DELETE":
            return jsonify({
                "ok": False,
                "error": "Konfirmasi 'DELETE' belum dikirim.",
            }), 400
        return _wrap(lambda: delete_rule(body.get("filter_id")))()

    @app.route("/api/filters/rule/preview", methods=["POST"])
    def api_filters_rule_preview():
        """Cek Target langsung dari isian form (belum tersimpan)."""
        def work():
            body = request.get_json(silent=True) or {}
            built = build_rule(
                body.get("name") or "Pratinjau",
                body.get("storage_scope", body.get("storage_id")),
                body.get("free_pct_enabled", body.get("use_free_space")),
                body.get("free_pct", body.get("free_storage_percent", 15)),
                body.get("retention_enabled", body.get("use_retention")),
                body.get("retention_days", body.get("days")),
                body.get("retention_strategy", "dashboard"),
                body.get("background", True),
                body.get("execute_interval", body.get("interval", 60)),
                body.get("limit", 100),
            )
            result = preview_query(built["query"], built["storage_id"],
                                   built["limit"])
            result["rule"] = {
                "name": built["name"],
                "triggers": built["triggers"],
                "free_percent": built["free_percent"],
                "used_percent": built["used_percent"],
                "retention_days": built["retention_days"],
                "retention_cutoff": built["retention_cutoff"],
                "retention_strategy": built["retention_strategy"],
                "storage_id": built["storage_id"],
                "limit": built["limit"],
                "execute_interval": built["execute_interval"],
            }
            result["storage_scope_label"] = storage_scope_label(
                built["storage_id"], (read_storage_areas() or {}).get("areas") or [])
            result["explanation"] = describe_rule(built)
            result["safety"] = safety_summary(built["query"])
            return result

        return _wrap(work)()

    @app.route("/api/filters/rule/refresh", methods=["POST"])
    def api_filters_rule_refresh():
        body = request.get_json(silent=True) or {}
        return _wrap(lambda: refresh_retention(body.get("filter_id")))()

    return {
        "page": ["/filter", "/filter.html"],
        "api": ["/api/filters/list", "/api/filters/status",
                "/api/filters/preview", "/api/filters/save",
                "/api/filters/template", "/api/filters/run-once",
                "/api/filters/update-disk", "/api/filters/logs",
                "/api/filters/rule", "/api/filters/rule/save",
                "/api/filters/rule/delete", "/api/filters/rule/preview",
                "/api/filters/rule/refresh"],
    }


def _rule_candidates(query: dict, storage_id, limit: int) -> list:
    """Event yang cocok dengan aturan, urut TERLAMA lebih dulu."""
    ignored = []
    where_sql, params = build_where(query, storage_id, ignored)
    with db_connect() as conn, conn.cursor() as cursor:
        cursor.execute(
            "SELECT E.Id, E.MonitorId, COALESCE(E.DiskSpace,0) AS DiskSpace, "
            "E.StartDateTime, E.EndDateTime "
            f"FROM Events E WHERE {where_sql} "
            "ORDER BY E.Id ASC LIMIT %s",
            tuple(params) + (int(limit),),
        )
        return list(cursor.fetchall())


def run_rule_once(filter_id, confirm: bool = False) -> dict:
    """Jalankan SATU aturan purge (bukan hanya PurgeWhenFull).

    Dua pemicu diperlakukan berbeda, sesuai sifatnya:

      * `free_storage` (DiskPercent) -- hanya bertindak bila pemakaian
        storage yang diukur SUDAH mencapai ambang. Sama seperti zmfilter.
      * `retention` (umur rekaman)   -- tanggal potong disegarkan dulu, lalu
        rekaman yang lebih tua dihapus tanpa menunggu disk penuh.

    Penghapusan memakai endpoint ZM `events/<id>.json` (Event::delete()),
    sehingga file rekaman, baris `Frames`, `Stats`, dan `Events` ikut bersih.
    """
    import zm_purge

    filter_id = normalize_filter_id(filter_id)
    state = read_filter_by_id(filter_id)
    if not state["auto_delete"]:
        raise ValueError(
            f"Filter '{state['name']}' bukan filter penghapus (AutoDelete=0), "
            "jadi tidak ada rekaman yang boleh dihapus lewat filter ini."
        )
    if not state["safety"].get("only_finished"):
        raise ValueError(
            f"Filter '{state['name']}' tidak memuat syarat 'EndDateTime IS NOT "
            "NULL'. Rekaman yang masih berjalan bisa ikut terhapus, jadi "
            "eksekusi ditolak. Simpan ulang aturan dari form agar syarat "
            "pengaman dipasang kembali."
        )

    refreshed = refresh_retention(filter_id)
    if refreshed.get("refreshed"):
        state = read_filter_by_id(filter_id)

    disk_term = find_term(state["query"]["terms"], DISK_ATTR)
    days = parse_retention_days(state["query"])
    result = {
        "ok": True,
        "filter_id": filter_id,
        "filter_name": state["name"],
        "triggers": {"free_storage": disk_term is not None,
                     "retention": days is not None},
        "retention_days": days,
        "retention_cutoff": None,
        "retention_refresh": refreshed.get("message"),
        "limit": state["limit"],
        "matched": 0,
        "matched_bytes": 0,
        "matched_human": _human_bytes(0),
        "deleted": 0,
        "failed": 0,
        "freed_bytes": 0,
        "freed_human": _human_bytes(0),
        "skipped_reason": None,
        "storage_scope": ("all" if state.get("storage_id") is None
                          else int(state["storage_id"])),
        "storage_id": None,
        "storage_name": None,
        "threshold_used_percent": None,
        "threshold_free_percent": None,
        "current_used_percent": None,
        "items": [],
    }
    if days is not None:
        result["retention_cutoff"] = retention_cutoff(days)

    capacity_hit = False
    storage_area = None
    if disk_term is not None:
        try:
            threshold = int(round(float(disk_term.get("val"))))
        except (TypeError, ValueError):
            threshold = 95
        storage = read_storage_areas()
        if not storage.get("ok"):
            raise RuntimeError(storage.get("error") or "Data storage tidak terbaca.")
        storage_area = disk_target(storage["areas"], state.get("storage_id"))
        used_now = storage_area["used_percent"] if storage_area else 0.0
        capacity_hit = used_now >= threshold
        result.update({
            "threshold_used_percent": threshold,
            "threshold_free_percent": used_to_free(threshold),
            "current_used_percent": used_now,
            # `storage_name`/`storage_id` di sini adalah storage yang BENAR-BENAR
            # diukur ZoneMinder; `storage_scope` di atas adalah yang tersimpan
            # di aturan. Pada mode "Seluruh Storage" keduanya berbeda, dan itu
            # justru informasi yang dibutuhkan operator.
            "storage_name": storage_area["name"] if storage_area else "-",
            "storage_id": storage_area["id"] if storage_area else None,
        })

    if not capacity_hit and days is None:
        if disk_term is None:
            # Teoretis tidak terjadi (minimal satu pemicu divalidasi), tetapi
            # pesan yang salah lebih buruk daripada tidak ada pesan.
            result["skipped_reason"] = (
                "Aturan ini belum dapat dijalankan: tidak ada pemicu kapasitas "
                "maupun masa penyimpanan yang terbaca dari kriteria tersimpan."
            )
        else:
            result["skipped_reason"] = (
                f"Pemakaian storage {result['storage_name']} saat ini "
                f"{result['current_used_percent']:.2f}%, sedangkan ambang hapus "
                f"{result['threshold_used_percent']}%. Aturan ini tidak punya "
                "pemicu masa penyimpanan, jadi belum ada yang perlu dihapus."
            )
        return result

    if not confirm:
        raise ValueError("Konfirmasi penghapusan tidak diterima.")

    preview = preview_query(state["query"], state.get("storage_id"),
                           state["limit"])
    result["matched"] = int(preview["matched"])
    result["matched_bytes"] = int(preview["matched_bytes"])
    result["matched_human"] = preview["matched_human"]

    for row in _rule_candidates(state["query"], state.get("storage_id"),
                               state["limit"]):
        event_id = int(row["Id"])
        size = int(row.get("DiskSpace") or 0)
        status = zm_purge._zm_delete(f"events/{event_id}.json")
        if status in (200, 201, 204):
            result["deleted"] += 1
            result["freed_bytes"] += size
            result["items"].append({"id": event_id,
                                    "monitor": row.get("MonitorId"),
                                    "bytes": size, "status": "dihapus"})
        else:
            result["failed"] += 1
            result["items"].append({"id": event_id,
                                    "monitor": row.get("MonitorId"),
                                    "bytes": size,
                                    "status": f"gagal (HTTP {status})"})

    result["freed_human"] = _human_bytes(result["freed_bytes"])
    _audit({"action": "run_rule_once", "filter_id": filter_id,
            "filter_name": state["name"], "days": days,
            "deleted": result["deleted"], "failed": result["failed"],
            "freed_bytes": result["freed_bytes"],
            "items": result["items"][:200]})
    return result


def run_filter_proxy(filter_id, storage_scope=None, scope_sent=False) -> dict:
    """Jalankan filter SEKALI lewat jalur zm_purge (hanya PurgeWhenFull).

    ZoneMinder tidak menyediakan cara memicu satu filter dari luar container
    (`zmfilter.pl` dijalankan daemon). Untuk filter bernama PurgeWhenFull,
    dashboard bisa menirunya sendiri: itulah yang dilakukan run_once().
    Filter lain hanya dilaporkan, bukan ditebak.
    """
    import zm_purge

    state = read_filter_by_id(int(filter_id)) if filter_id not in (None, "") else None
    if state is None:
        state = zm_purge.read_filter()
    if state["name"] != zm_purge.FILTER_NAME:
        return {
            "ok": True,
            "skipped_reason": (
                f"Filter '{state['name']}' hanya dapat dijalankan oleh daemon "
                "zmfilter di dalam container ZoneMinder. Halaman ini bisa "
                "menyimpan kriteria dan menghitung pratinjau dampaknya, tetapi "
                "tidak mengeksekusi filter selain PurgeWhenFull."
            ),
            "filter_id": state["id"],
            "filter_name": state["name"],
            "deleted": 0,
            "failed": 0,
        }

    if scope_sent:
        # Cakupan storage ikut menentukan KAPAN filter terpicu (DiskPercent
        # diukur dari storage yang dipilih). Simpan dulu agar run_once()
        # memakai angka yang benar, sama seperti yang dilihat operator.
        save_filter_settings({"filter_id": state["id"],
                              "storage_scope": storage_scope})
    return zm_purge.run_once(confirm=True)
