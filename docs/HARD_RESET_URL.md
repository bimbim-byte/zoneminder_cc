# Hard Reset Semua Kamera Lewat URL

Panduan ini menjelaskan satu hal saja: **cara mematikan (hard reset) Capturing /
Analysing / Recording semua kamera hanya dengan membuka satu URL**, tanpa login
dashboard, tanpa klik satu-satu, dan tanpa menggantung walau ada kamera yang
RTSP-nya macet.

Semua yang tertulis di sini sudah dicocokkan dengan kode yang berjalan:

| Bagian kode | Fungsi |
|---|---|
| `html_dashboard/app.py` → `cameras_function()` (rute `/api/cameras/function`) | endpoint utamanya |
| `html_dashboard/auth.py` → `request_has_api_token()` | penerimaan `?token=` tanpa login |
| `html_dashboard/zm_triad.py` → `normalize_*`, `derive_function_from_triad()` | aturan nilai yang sah |
| `docker-compose.yml` → `FUNC_TOKEN=${FUNC_TOKEN:-}` | token masuk ke container |
| `scripts/_verify_func_url.py` | 33 pemeriksaan otomatis endpoint ini |

---

## 1. Apa yang sebenarnya dilakukan "hard reset"

ZoneMinder 1.38 tidak lagi memakai satu kolom `Function` untuk mengendalikan
kamera. Kontrol sebenarnya ada di **tiga kolom** (triad):

| Kolom | Nilai sah | Arti |
|---|---|---|
| `Capturing` | `None`, `Always`, `Ondemand` | apakah kamera (zmc) benar-benar menarik stream RTSP |
| `Analysing` | `None`, `Always` | apakah frame dianalisis untuk gerakan (beban CPU terbesar) |
| `Recording` | `None`, `OnMotion`, `Always` | apakah frame ditulis ke disk |

Hard reset = **ketiganya diisi `None`**.

```
Capturing = None   -> zmc berhenti, stream RTSP tidak ditarik, CPU & bandwidth turun
Analysing = None   -> tidak ada evaluasi gerakan
Recording = None   -> tidak ada file baru ditulis
```

Yang **tidak** diubah:

- **`Enabled` tidak pernah disentuh.** Kamera tetap terdaftar di ZoneMinder dan
  tetap muncul di dashboard dengan triad `None/None/None`. Ini keputusan sadar:
  memaksa `Enabled=0` memang menurunkan CPU, tapi kameranya "hilang" dari
  daftar dan harus diaktifkan ulang satu-satu nanti.
- **Konfigurasi kamera lain tidak disentuh** — IP, path RTSP, resolusi, zone,
  encoding, storage: semuanya tetap. Hanya triad yang berubah.
- **Tidak ada event/rekaman lama yang dihapus.** Hard reset menghentikan
  perekaman **baru**; file lama di `/mnt/zoneminder_rec` tetap ada.

Kolom `Function` legacy tetap diisi otomatis oleh `derive_function_from_triad()`
supaya skema database (yang `NOT NULL`) tetap konsisten. Saat triad `None/None/None`,
`Function` menjadi `None` — itu normal dan bukan kerusakan.

---

## 2. Prasyarat: membuat token sekali saja

Endpoint ini bisa dipanggil dari URL biasa (tanpa cookie login) **hanya jika**
server punya `FUNC_TOKEN`. Bila `FUNC_TOKEN` kosong, endpoint **fail closed**:
tanpa token terkonfigurasi tidak ada yang lolos, dan URL akan membalas
`401 Butuh login sesi atau parameter token yang benar.`

### Langkah (sekali saja)

```bash
# 1. Masuk ke folder repo
cd /home/rsui/zoneminder_cc

# 2. Buat token acak 43 karakter
python3 -c "import secrets;print(secrets.token_urlsafe(32))"
# contoh keluaran: 8Kz1Q... (SIMPAN — dipakai di semua URL di bawah)
```

3. Buka `.env`, isi baris yang sudah tersedia (jangan menambah baris baru):

```dotenv
FUNC_TOKEN=8Kz1Q...hasil-generate-tadi...
```

4. Terapkan ke container:

```bash
sudo docker compose up -d camera-dashboard
```

`docker-compose.yml` sudah meneruskan variabel itu (`- FUNC_TOKEN=${FUNC_TOKEN:-}`),
jadi tidak ada perubahan file lain yang diperlukan.

### Alternatif tanpa mengubah `.env` dan tanpa restart

`auth.py` membaca `FUNC_TOKEN` lebih dulu; bila kosong ia membaca file
`/app/data/func_token.txt` (di host: `data/func_token.txt`) **setiap request**.
Artinya token bisa dipasang/diganti tanpa rebuild image:

```bash
printf '%s' 'TOKEN-RAHASIA-ANDA' > data/func_token.txt
chmod 600 data/func_token.txt      # sudah masuk .gitignore, jangan di-commit
```

Setelah file itu ada, URL langsung berlaku — tidak perlu restart container.

> Catatan keamanan singkat: siapa pun yang tahu token ini bisa mematikan seluruh
> kamera. Perlakukan seperti password. Untuk mencabutnya: kosongkan `FUNC_TOKEN`
> dan hapus `data/func_token.txt`, lalu restart container — endpoint kembali
> menuntut login sesi biasa.

---

## 3. Cookbook URL (tinggal salin)

Ganti dua hal pada setiap URL:

- `<IP>` → IP server, misal `10.121.1.38`
- `TOKEN` → isi `FUNC_TOKEN` Anda

### 3.1 Matikan penuh semua kamera (hard reset sesungguhnya)

```
https://<IP>:9443/api/cameras/function?token=TOKEN&capture=None&analysis=None&record=None
```

Efek: semua kamera → `Capturing=None`, `Analysing=None`, `Recording=None`.
`Enabled` tetap seperti sekarang.

### 3.2 Lihat dulu tanpa mengubah apa pun (WAJIB dicoba pertama kali)

```
https://<IP>:9443/api/cameras/function?token=TOKEN&capture=None&analysis=None&record=None&dryrun=1
```

Tidak ada satu pun POST ke ZoneMinder. Responsnya menunjukkan kondisi `now`
sekarang, rencana `to`, dan `would_change` — jumlah kamera yang benar-benar akan
berubah.

### 3.3 Matikan hanya Capturing (paling ringan, paling mudah dibalik)

```
https://<IP>:9443/api/cameras/function?token=TOKEN&capture=None
```

`Analysing` dan `Recording` **dibiarkan apa adanya** per kamera. Ini yang
dimaksud *partial update*: parameter yang tidak disebut tidak diubah.

### 3.4 Matikan hanya Analysing (CPU turun, rekaman tetap jalan)

```
https://<IP>:9443/api/cameras/function?token=TOKEN&analysis=None
```

Berguna saat ingin tetap merekam tetapi CPU sudah kritis.

### 3.5 Hanya kamera tertentu

```
https://<IP>:9443/api/cameras/function?token=TOKEN&ids=5,12,40&capture=None&analysis=None&record=None
```

`ids` menerima `all` atau daftar ID dipisah koma tanpa spasi. ID yang tidak ada
di ZoneMinder akan diabaikan; bila tidak satu pun cocok, balasannya
`400 Tidak ada kamera yang cocok dengan parameter ids.`

### 3.6 Pulihkan ke kondisi sebelum dimatikan

```
https://<IP>:9443/api/cameras/function?token=TOKEN&restore=1
```

`restore=1` memutar ulang triad yang dicatat di `data/camera_functions.json`.
Catatan itu diambil **sebelum** perubahan diterapkan (snapshot), jadi tetap bisa
dipulihkan walau hard reset tadi hanya sebagian yang sukses dan walau
pemanggilan sebelumnya hanya mematikan satu kolom.

Aturan pencatatannya:

- Sebelum mengubah, setiap kamera yang `Capturing`-nya **bukan** `None` dicatat
  triad aktifnya lebih dulu. Kamera yang memang sudah `None` tidak dicatat
  ulang (catatan lamanya dipertahankan, kalau ada).
- Setelah perubahan, catatan hanya diperbarui untuk kamera yang **berhasil**
  dan berakhir dengan `Capturing != None`. Jadi hard reset tidak pernah menimpa
  catatan pemulihan dengan nilai `None`.
- Bila sebuah kamera sama sekali tidak punya catatan (mis. belum pernah diubah
  lewat dashboard, atau file catatannya hilang), `restore=1` **tidak mengubah
  apa pun** untuk kamera itu: yang dipakai adalah triad kondisi saat itu. Jadi
  `restore=1` tidak akan "menghidupkan" kamera yang memang sudah `None` sebelum
  hard reset.

### 3.7 Nyalakan kembali ke mode deteksi + rekam (Modect penuh)

```
https://<IP>:9443/api/cameras/function?token=TOKEN&capture=Always&analysis=Always&record=OnMotion
```

Nilai lain yang lazim:

| Maksud | URL parameter |
|---|---|
| Modect (deteksi gerak + rekam saat gerak) | `capture=Always&analysis=Always&record=OnMotion` |
| Mocord (rekam terus + deteksi) | `capture=Always&analysis=Always&record=Always` |
| Record (rekam terus, tanpa deteksi) | `capture=Always&analysis=None&record=Always` |
| Monitor (stream hidup, tanpa rekam) | `capture=Always&analysis=None&record=None` |
| Mati total | `capture=None&analysis=None&record=None` |

### 3.8 Kamera banyak / RTSP macet — atur timeout & paralelisme

```
https://<IP>:9443/api/cameras/function?token=TOKEN&capture=None&analysis=None&record=None&timeout=3&pool=16
```

- `timeout` (default `5`, batas 1–30 detik): batas waktu **per kamera**.
  Habis waktu → dicatat `"error": "timeout"` dan proses lanjut ke kamera lain.
- `pool` (default `8`, batas 1–32): jumlah kamera yang diproses bersamaan.

Untuk 100+ kamera dengan sebagian RTSP mati: `timeout=3&pool=16` adalah titik
seimbang. Naikkan `pool` hanya kalau ZoneMinder sendiri masih responsif.

---

## 4. Versi terminal (curl) — untuk skrip / `nohup`

Browser cukup untuk sekali pakai. Untuk uji beban berulang, curl lebih akurat
karena `--max-time` memberi batas waktu total yang tidak bisa digantung.

```bash
IP=10.121.1.38
TOKEN='isi-func-token-anda'
BASE="https://$IP:9443/api/cameras/function"
```

### 4.1 Cek dulu (dry run)

```bash
curl -sk --max-time 120 \
  "$BASE?token=$TOKEN&capture=None&analysis=None&record=None&dryrun=1" \
  | python3 -m json.tool | head -40
```

### 4.2 Hard reset

```bash
curl -sk --max-time 300 \
  "$BASE?token=$TOKEN&capture=None&analysis=None&record=None&timeout=3&pool=16" \
  | python3 -m json.tool
```

### 4.3 Jalankan di latar belakang, hasil masuk file

```bash
nohup curl -sk --max-time 600 \
  "$BASE?token=$TOKEN&capture=None&analysis=None&record=None&timeout=3&pool=16" \
  -o /tmp/hard_reset.json >/tmp/hard_reset.log 2>&1 &

sleep 5; python3 -m json.tool /tmp/hard_reset.json | head -20
```

### 4.4 Cetak hanya ringkasan

```bash
curl -sk --max-time 300 \
  "$BASE?token=$TOKEN&capture=None&analysis=None&record=None" \
  | python3 -c 'import json,sys; d=json.load(sys.stdin); print("total",d["total"],"ok",d["success_count"],"gagal",d["fail_count"],"detik",d["elapsed"])'
```

### 4.5 Lihat kamera mana yang gagal

```bash
curl -sk --max-time 300 "$BASE?token=$TOKEN&restore=1" \
  | python3 -c 'import json,sys; d=json.load(sys.stdin); [print(k, v) for k,v in (d.get("failed") or {}).items()] or print("semua sukses")'
```

### 4.6 Token lewat header (tidak muncul di URL / access log)

Endpoint menerima `X-Func-Token` selain `?token=`:

```bash
curl -sk --max-time 300 -H "X-Func-Token: $TOKEN" \
  "$BASE?capture=None&analysis=None&record=None"
```

---

## 5. Referensi parameter

Query string, semua opsional kecuali minimal satu dari `capture`/`analysis`/`record`
(atau `restore=1`).

| Parameter | Alias | Nilai | Default | Keterangan |
|---|---|---|---|---|
| `token` | — | string | — | `FUNC_TOKEN`. Wajib bila tidak ada sesi login. Bisa diganti header `X-Func-Token`. |
| `ids` | — | `all` atau `5,12,40` | semua kamera | Target terbatas. Selain angka → `400`. |
| `capture` | `capturing` | `None` `Always` `Ondemand` | tidak diubah | Kolom `Capturing`. |
| `analysis` | `analysing` | `None` `Always` | tidak diubah | Kolom `Analysing`. |
| `record` | `recording` | `None` `OnMotion` `Always` | tidak diubah | Kolom `Recording`. |
| `enabled` | — | tidak dipakai | — | **Diabaikan.** `Enabled` selalu mengikuti nilai sekarang. |
| `timeout` | — | 1–30 (detik) | `5` | Batas waktu per kamera. Di luar rentang dipotong ke batas terdekat. |
| `pool` | — | 1–32 | `8` | Jumlah worker paralel. |
| `dryrun` | `dry_run` | `1` `true` `yes` `on` | `0` | Hitung rencana, tidak mengirim POST apa pun. |
| `restore` | — | `1` `true` `yes` `on` | `0` | Pakai triad tersimpan; `capture`/`analysis`/`record` diabaikan. |

### Tabel nilai yang diterima (normalisasi, case-insensitive)

| Kolom | Diterima | Hasil |
|---|---|---|
| `Capturing` | `None`, `off`, `0`, `false` | `None` |
| | `Ondemand`, `demand` | `Ondemand` |
| | `Always`, `on`, `1`, `true` | `Always` |
| `Analysing` | `Always`, `on`, `1`, `true`, `yes`, `modect`, `mocord` | `Always` |
| | `None`, `off`, `0`, `false`, `no` | `None` |
| `Recording` | `Always`, `record`, `mocord` | `Always` |
| | `OnMotion`, `motion`, `modect`, `nodect` | `OnMotion` |
| | `None`, `off`, `0`, `false` | `None` |

### Catatan penting: nilai yang tidak sah tidak mematikan apa pun

Nilai di luar tabel di atas **tidak** menghasilkan error 400. `normalize_*()`
akan memakai **kondisi kamera saat ini** sebagai gantinya. Artinya salah tulis
seperti `capture=Non` (kurang `e`) tidak mematikan kamera mana pun — permintaan
tetap `200 completed`, tapi tidak ada yang berubah untuk kolom itu.

Karena itu selalu periksa `would_change` lewat `dryrun=1` lebih dulu, jangan
mengandalkan "sudah dapat HTTP 200 berarti sudah mati".

---

## 6. Membaca respons

### Hard reset / restore (`apply` / `restore`)

```json
{
  "status": "completed",
  "action": "apply",
  "total": 123,
  "success_count": 121,
  "fail_count": 2,
  "failed": {
    "57": {"status": "failed", "error": "timeout"},
    "88": {"status": "failed", "error": "Monitor[Capturing]: Invalid value"}
  },
  "elapsed": 6.42,
  "detail": {
    "1": {"status": "ok", "capturing": "None", "analysing": "None", "recording": "None", "elapsed": 0.21}
  }
}
```

Cara bacanya:

- `status = "completed"` → proses selesai untuk semua target (bukan berarti semua sukses).
- `success_count` / `fail_count` → jumlah kamera.
- `failed` → **hanya** yang gagal, dengan alasan ringkas. `"timeout"` artinya
  ZoneMinder tidak menjawab dalam batas `timeout` — kamera itu perlu diulang
  dengan `ids=` tersendiri dan `timeout` lebih besar.
- `elapsed` → detik total.

### Dry run

```json
{
  "status": "dry-run",
  "total": 123,
  "would_change": 120,
  "details": [
    {"id": 1, "name": "Gudang", "now": {"capturing": "Always", "analysing": "Always",
     "recording": "OnMotion", "enabled": true},
     "to": {"capturing": "None", "analysing": "None", "recording": "None"},
     "changed": true}
  ]
}
```

`would_change` = jumlah kamera yang triad-nya benar-benar berubah. Kalau angkanya
`0` padahal Anda menekan hard reset, berarti kamera sudah mati sebelumnya.

### Pesan error yang mungkin muncul

| HTTP | Body | Arti |
|---|---|---|
| 401 | `Butuh login sesi atau parameter token yang benar.` | `FUNC_TOKEN` kosong di server, atau token salah/tidak dikirim. |
| 400 | `Sebutkan minimal satu dari capture/analysis/record atau pakai restore=1.` | URL tidak menyebut satu pun parameter fungsi. |
| 400 | `ids harus angka dipisah koma, contoh ids=5,12,40` | Ada `ids` non-angka, misal `ids=5, 12` (spasi) atau `ids=cam1`. |
| 400 | `Tidak ada kamera yang cocok dengan parameter ids.` | Semua ID di `ids` tidak ada di ZoneMinder. |
| 400 | `parameter timeout bukan angka: '...'` | `timeout`/`pool` bukan angka. |
| 502 | `Daftar kamera kosong atau ZoneMinder tidak menjawab.` | API ZoneMinder tidak bisa dibaca — cek container `zoneminder`. |

---

## 7. Kenapa endpoint ini tidak menggantung (bukti)

Jalur UI lama memanggil kamera satu per satu secara berurutan. Satu RTSP mati =
satu request menunggu lama = seluruh proses terlihat hang.

Endpoint `/api/cameras/function` menutup tiga celah itu:

1. **Paralel** — `ThreadPoolExecutor(max_workers=pool)`, default 8 kamera sekaligus.
2. **Batas waktu per kamera** — `zm_post_monitor(..., timeout=timeout)`; habis
   waktu dicatat `"timeout"` dan proses lanjut.
3. **Respons ringkas** — hanya ringkasan + detail, tanpa streaming body.

Hasil pengujian yang sudah dijalankan:

- `scripts/_verify_func_url.py` — 33 pemeriksaan, **semua bersih**. Mencakup:
  penolakan 401 (tanpa token / token salah / header salah / `FUNC_TOKEN` kosong),
  400 tanpa parameter fungsi, partial update (`capture=None` saja → `Analysing`
  dan `Recording` tiap kamera dipertahankan, `Enabled` tidak berubah: `1` tetap
  `1`, `0` tetap `0`), matikan penuh + `restore=1` (triad kembali dan `Function`
  ikut kembali ke `Modect`), `dryrun` (nol POST, `would_change` benar), satu
  kamera macet (`pool=3`, `timeout=2` → HTTP 200, 2 sukses 1 gagal berisi
  `"timeout"`, dan kamera macet tidak menahan yang lain), serta isolasi endpoint
  (endpoint API lain tetap `401` tanpa sesi).
- Uji hang terpisah — 60 kamera, 6 di antaranya sengaja menggantung 10 detik,
  `pool=8`, `timeout=3` → selesai `elapsed = 3.68s`; 6 kamera macet tercatat
  `timeout`, sisanya `ok`. Tanpa batas waktu, konfigurasi yang sama tidak mungkin
  selesai di bawah 10 detik.

---

## 8. Urutan aman yang disarankan

1. **Dry run** — pastikan `would_change` masuk akal dan daftar kameranya benar.
   ```
   ?token=TOKEN&capture=None&analysis=None&record=None&dryrun=1
   ```
2. **Catat kondisi awal** — `restore=1` bergantung pada `data/camera_functions.json`.
   Bila ragu, salin dulu file itu:
   ```bash
   cp data/camera_functions.json data/camera_functions.json.bak-$(date +%F)
   ```
3. **Hard reset** — dengan `timeout=3&pool=16`.
4. **Baca `failed`** — ulangi kamera yang timeout saja:
   ```
   ?token=TOKEN&ids=57,88&capture=None&analysis=None&record=None&timeout=10
   ```
5. **Pulihkan bila perlu** — `?token=TOKEN&restore=1`.

---

## 9. Troubleshooting

| Gejala | Penyebab paling sering | Tindakan |
|---|---|---|
| Browser membuka halaman login, bukan JSON | endpoint tidak dikenali sebagai API + tidak ada token valid | tambahkan `?token=...`; kalau tetap, cek `FUNC_TOKEN` benar-benar terisi di container: `sudo docker compose exec camera-dashboard printenv FUNC_TOKEN` |
| `401` padahal token sudah di URL | token di `.env` belum diterapkan (container belum di-`up -d`) atau ada spasi/enter ikut tersalin | tulis ulang `.env` tanpa spasi; `sudo docker compose up -d camera-dashboard`; atau pakai `data/func_token.txt` |
| Semua `failed` dengan `timeout` | ZoneMinder sedang lambat / DB terkunci / `pool` terlalu besar | turunkan `pool=4`, naikkan `timeout=10`, ulangi per kelompok `ids` |
| `status: completed` tapi kamera masih merekam | yang dimatikan hanya sebagian triad (mis. hanya `capture`), atau nilai salah tulis jatuh ke kondisi lama | pakai ketiganya: `capture=None&analysis=None&record=None`; verifikasi lewat dryrun |
| `502 Daftar kamera kosong` | ZoneMinder down atau API tidak menjawab | `sudo docker compose ps`, `sudo docker compose logs --tail=100 zoneminder` |
| Ingin membatalkan akses token | token bocor / tidak dipakai lagi | kosongkan `FUNC_TOKEN`, hapus `data/func_token.txt`, `sudo docker compose up -d camera-dashboard` |

Verifikasi cepat bahwa endpoint hidup (tanpa mengubah apa pun):

```bash
curl -sk -o /dev/null -w '%{http_code}\n' \
  "https://<IP>:9443/api/cameras/function?token=$TOKEN&dryrun=1&capture=None"
# 200 = token diterima, 401 = token/konfigurasi belum benar
```

---

## 10. Batas yang jujur — apa yang BELUM diuji

Bagian ini penting supaya tidak ada klaim berlebih.

| Hal | Status |
|---|---|
| Logika endpoint (paralel, timeout, partial update, restore, token, dry run) | **Sudah diuji** — `scripts/_verify_func_url.py` 33 pemeriksaan bersih, memakai ZoneMinder tiruan. |
| Uji hang 60 kamera / 6 macet | **Sudah diuji** pada ZoneMinder tiruan — selesai 3.68 s, bukan menggantung. |
| Penerapan ke 123 kamera produksi lewat container yang berjalan | **BELUM diuji.** Container `camera-dashboard` belum di-restart setelah `FUNC_TOKEN` diisi, dan Docker tidak bisa dijalankan dari sesi kerja ini (socket permission). |
| Perilaku ZoneMinder 1.38.32 asli saat 100+ monitor di-POST serentak | **Belum diukur langsung.** Karena itu mulailah dari `dryrun=1`, lalu kelompok kecil `ids=`, baru seluruh kamera. |

Artinya: kontrak URL di dokumen ini sesuai kode, tetapi bukti beban penuh di
server produksi masih harus Anda ambil sendiri dengan langkah di bagian 8.
Kalau `elapsed` melonjak atau `failed` banyak berisi `timeout`, itu sinyal
ZoneMinder (bukan endpoint) yang kewalahan — turunkan `pool`, naikkan `timeout`,
dan proses per kelompok.

---

## 11. Ringkasan satu baris

```
https://<IP>:9443/api/cameras/function?token=TOKEN&dryrun=1&capture=None&analysis=None&record=None
   ↓ (kalau would_change & daftar kamera sudah benar)
https://<IP>:9443/api/cameras/function?token=TOKEN&capture=None&analysis=None&record=None&timeout=3&pool=16
   ↓ (kalau perlu kembali)
https://<IP>:9443/api/cameras/function?token=TOKEN&restore=1
```
