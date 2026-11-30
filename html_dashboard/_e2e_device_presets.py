"""E2E empat preset perangkat (Sony/Hikvision) terhadap ZoneMinder 1.38.6 hidup.

Dijalankan di dalam container dashboard:
    docker exec camera-dashboard python3 /app/_e2e_device_presets.py

Yang diuji, untuk SETIAP preset:
  1. payload yang dibangun build_zone_preset_payload() berisi SEMUA field
     numerik sebagai string angka (bukan None/kosong/float),
  2. zone benar-benar dibuat lewat POST /zm/api/zones.json,
  3. nilai yang TERSIMPAN di ZoneMinder (baca ulang) sama dengan yang diminta,
  4. konversi persen -> piksel tepat int(pct * Area / 100),
  5. monitor uji dihapus kembali (tidak menyentuh 123 monitor produksi).

Catatan area: polygon layar penuh 1280x720 berkoordinat 0..1279 / 0..719,
jadi Area = 1279*719 = 919601 piksel.
"""
import json

import app

W, H = 1280, 720
AREA = (W - 1) * (H - 1)

# preset: CheckMethod, MinPT, MaxPT, alarm(min,max), FilterX, FilterY,
#         filter(min,max), blob(min,max), MinBlobs, MaxBlobs
SPECS = [
    ("Sony Indoor",       "Blobs",         15, 0, (2, 85), 3, 3, (2, 85), (1, 0), 1, 0),
    ("Sony Outdoor",      "Blobs",         18, 0, (2, 80), 3, 3, (2, 80), (1, 0), 1, 0),
    ("Hikvision Indoor",  "AlarmedPixels", 16, 0, (3, 0),  0, 0, (0, 0),  (0, 0), 0, 0),
    ("Hikvision Outdoor", "AlarmedPixels", 20, 0, (4, 0),  0, 0, (0, 0),  (0, 0), 0, 0),
]

FAIL = []


def check(cond, label, detail=""):
    print(("   [OK]   " if cond else "   [FAIL] ") + label + ("  " + detail if detail else ""))
    if not cond:
        FAIL.append(label + (" " + detail if detail else ""))


def px(pct):
    return int(pct * AREA / 100)


def fresh_monitors():
    app.MONITOR_CACHE["data"] = None
    app.MONITOR_CACHE["ts"] = 0
    return app.get_all_monitors_cached() or []


def is_numeric_string(v):
    """True bila nilai bisa dibaca ZM sebagai angka standar (bukan float ilmiah)."""
    if v is None:
        return False
    s = str(v).strip()
    if s == "":
        return False
    try:
        int(s)
        return True
    except ValueError:
        return False


def make_monitor(name):
    payload = app.build_zm138_full_payload(
        name=name,
        path="rtsp://probe:probe@127.0.0.1:554/probe",
        width=str(W), height=str(H),
        capturing="None", analysing="None", recording="None",
        function="None",
    )
    ok, msg, _ = app.zm_post_monitor("monitors.json", payload)
    if not ok:
        print("POST monitor gagal:", msg)
        return None
    for m in fresh_monitors():
        if m.get("name") == name:
            return m.get("id")
    return None


NUM_FIELDS = (
    "MinPixelThreshold", "MaxPixelThreshold",
    "MinAlarmPixels", "MaxAlarmPixels",
    "MinFilterPixels", "MaxFilterPixels",
    "MinBlobPixels", "MaxBlobPixels",
    "FilterX", "FilterY", "MinBlobs", "MaxBlobs",
    "OverloadFrames", "ExtendAlarmFrames",
    "Area", "AlarmRGB", "MonitorId", "NumCoords",
)


def run_one(preset, method, minpt, maxpt, alarm, fx, fy, filt, blob, minblobs, maxblobs):
    print("\n=== %s ===" % preset)

    # ---- 1. payload: semua field numerik harus string angka ----
    payload, name = app.build_zone_preset_payload(7, preset, W, H)
    check(name == preset, "nama preset kanonik", name)

    bad = []
    for f in NUM_FIELDS:
        k = "Zone[%s]" % f
        if k not in payload:
            continue
        if not is_numeric_string(payload[k]):
            bad.append("%s=%r" % (f, payload[k]))
    check(not bad, "semua field numerik = string angka", ", ".join(bad))

    # ---- 2. buat monitor uji lalu terapkan preset ----
    uname = "__e2e_" + preset.lower().replace(" ", "_")
    for m in fresh_monitors():
        if str(m.get("name", "")).startswith("__e2e_"):
            app.zm_delete("monitors/%s.json" % m.get("id"))

    mid = make_monitor(uname)
    if not mid:
        FAIL.append(preset + ": monitor uji gagal dibuat")
        return
    print("   monitor uji:", mid)

    try:
        res = app.ensure_zone_with_preset(mid, preset, overwrite=False, width=W, height=H)
        print("   ensure_zone:", {k: res.get(k) for k in
                                  ("created", "skipped", "zone_id", "reason")})
        check(res.get("created") is True, "zone dibuat", str(res.get("reason") or ""))

        zones = app.get_monitor_zones(mid) or []
        check(len(zones) == 1, "tepat 1 zone", "dapat %d" % len(zones))
        if not zones:
            return
        z = zones[0]

        def eq(field, expected, label=None, note=""):
            got = z.get(field)
            ok = str(got) == str(expected)
            check(ok, label or field,
                  "%s%s" % (got, "" if ok else "  (harap %s%s)" % (
                      expected, "" if not note else " = " + note)))

        eq("Name", "All")
        eq("Type", "Active")
        eq("Units", "Percent")
        eq("CheckMethod", method)
        eq("MinPixelThreshold", minpt)
        eq("MaxPixelThreshold", maxpt)
        eq("MinAlarmPixels", px(alarm[0]), note="%d%%" % alarm[0])
        eq("MaxAlarmPixels", px(alarm[1]), note="%d%%" % alarm[1])
        eq("FilterX", fx)
        eq("FilterY", fy)
        eq("MinFilterPixels", px(filt[0]), note="%d%%" % filt[0])
        eq("MaxFilterPixels", px(filt[1]), note="%d%%" % filt[1])
        eq("MinBlobPixels", px(blob[0]), note="%d%%" % blob[0])
        eq("MaxBlobPixels", px(blob[1]), note="%d%%" % blob[1])
        eq("MinBlobs", minblobs)
        eq("MaxBlobs", maxblobs)
        eq("Area", AREA)
        eq("AlarmRGB", 16711680, note="255/0/0")
        eq("OverloadFrames", 0)
        eq("ExtendAlarmFrames", 0)
        eq("Coords", "0,0 %d,0 %d,%d 0,%d" % (W - 1, W - 1, H - 1, H - 1))
    finally:
        for zz in app.get_monitor_zones(mid) or []:
            app.zm_delete("zones/%s.json" % zz.get("Id"))
        app.zm_delete("monitors/%s.json" % mid)
        print("   cleanup monitor", mid)


def main():
    print("preset terdaftar:", len(app.zone_presets_public()))
    names = [p["name"] for p in app.zone_presets_public()]
    print("urutan:", names)
    for n in ("Sony Indoor", "Sony Outdoor", "Hikvision Indoor", "Hikvision Outdoor"):
        check(n in names, "terdaftar di API publik", n)

    # alias yang harus tetap dikenali (dipakai kolom Excel)
    for alias, want in (("sony_indoor", "Sony Indoor"),
                        ("SONY OUTDOOR", "Sony Outdoor"),
                        ("hikvision-indoor", "Hikvision Indoor"),
                        ("HikvisionOutdoor", "Hikvision Outdoor")):
        got = app.normalize_zone_preset(alias)
        check(got == want, "alias %r -> %r" % (alias, want), str(got))

    before = [m.get("id") for m in fresh_monitors()]

    for spec in SPECS:
        run_one(*spec)

    print("\n================ RINGKASAN ================")
    after = fresh_monitors()
    left = [m for m in after if str(m.get("name", "")).startswith("__e2e_")]
    print("monitor uji tersisa:", [(m.get("id"), m.get("name")) for m in left])
    print("jumlah monitor sekarang:", len(after), "(sebelum:", len(before), ")")
    check(not left, "tidak ada monitor uji tertinggal")
    check(len(after) == len(before), "jumlah monitor produksi tidak berubah")

    if FAIL:
        print("\nGAGAL:", len(FAIL))
        for f in FAIL:
            print(" -", f)
        raise SystemExit(1)
    print("\nSEMUA ASSERT LULUS")


if __name__ == "__main__":
    main()
