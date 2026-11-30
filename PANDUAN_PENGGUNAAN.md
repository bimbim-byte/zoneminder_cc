# 📖 Panduan Lengkap Penggunaan (Step-by-Step Guide)

Panduan ini ditujukan bagi siapa pun yang baru pertama kali mengunduh atau mengkloning repository ini dan ingin langsung menjalankan sistem **ZoneMinder CCTV Management** dengan mudah melalui **Command Prompt (CMD)** atau **PowerShell**.

---

## ❓ Menjawab Kebingungan: Apakah Harus Mengganti IP Manual?

> **Jawaban Singkat: TIDAK PERLU! Sistem sudah 100% OTOMATIS.**

Anda **TIDAK PERLU** mengedit kode program atau file konfigurasi apa pun untuk mengubah IP. 
- **Caddy Reverse Proxy**: Sudah dikonfigurasi dengan `:443` (otomatis menerima IP apa pun yang mengaksesnya).
- **Web Dashboard & JavaScript**: Menggunakan `window.location.hostname` (otomatis menyesuaikan dengan IP apa pun yang Anda ketik di browser).
- **Skrip Pembuat Sertifikat SSL**: Otomatis mendeteksi alamat IP lokal komputer Anda tanpa perlu Anda ketik manual.

### Lalu apa maksud `<IP_SERVER>` di panduan?
Tulisan `<IP_SERVER>` hanyalah petunjuk alamat yang **Anda ketik di browser** atau **aplikasi HP**:
- Jika membuka dari komputer server ini sendiri: cukup ketik `https://127.0.0.1/` atau `https://localhost/`.
- Jika membuka dari HP / Laptop lain yang terhubung ke WiFi yang sama: ketik alamat IP komputer ini, misalnya `https://192.168.1.50/`.

---

## 🔍 Cara Mengetahui Alamat IP Komputer Anda

Sebelum memulai, Anda bisa mengecek IP komputer Anda sendiri dengan cara:

### Pada Windows (CMD / PowerShell):
1. Buka **Command Prompt** atau **PowerShell**.
2. Ketik perintah:
   ```cmd
   ipconfig
   ```
3. Cari bagian **IPv4 Address** (biasanya berformat `192.168.x.x` atau `10.x.x.x`).  
   *Contoh:* `IPv4 Address. . . . . . . . . . . : 192.168.1.50`

### Pada Linux / WSL Ubuntu:
Ketik perintah:
```bash
hostname -I
```
Angka pertama yang muncul adalah IP lokal Anda.

---

## 🚀 Langkah-demi-Langkah Menjalankan Sistem

Pastikan aplikasi **Docker Desktop** sudah dibuka dan berjalan di komputer Anda.

### Langkah 1: Buka Command Prompt / PowerShell
Buka terminal PowerShell atau CMD, lalu arahkan ke folder proyek:
```cmd
cd E:\CodeFile\kemnaker\zoneminder_cc
```
*(Sesuaikan dengan lokasi folder tempat Anda menyimpan repository ini).*

---

### Langkah 2: Siapkan File Konfigurasi `.env`

Semua kredensial ZoneMinder disimpan di satu file `.env`. Salin dari template:

- **Windows (PowerShell / CMD):**
  ```cmd
  copy .env.example .env
  ```

- **Linux / WSL Ubuntu:**
  ```bash
  cp .env.example .env
  ```

Buka file `.env` dengan Notepad / nano. Hanya **satu hal yang wajib Anda ubah**,
sisanya biarkan default:

**1. Kunci keamanan dashboard (`DASH_SECRET_KEY`)** — baris ini masih berisi
nilai contoh dan akan ditolak saat start. Buat kunci acak:

- **Windows (PowerShell):**
  ```powershell
  [Convert]::ToBase64String((1..32 | % { Get-Random -Max 256 }))
  ```
- **Linux / WSL / Git Bash:**
  ```bash
  head -c 32 /dev/urandom | base64
  ```
- **Hanya punya Docker:**
  ```bash
  docker run --rm alpine/openssl rand -base64 32
  ```

Salin hasilnya ke baris berikut di `.env`:
```env
DASH_SECRET_KEY=hasil_perintah_di_atas
```

Cek dulu semuanya sudah benar sebelum menyalakan:
```bash
bash scripts/preflight.sh
```
Jika hasilnya `HASIL: SIAP`, lanjut ke langkah berikutnya.

> **Penting:** Jika Anda mengganti password di ZoneMinder, cukup ubah `ZM_PASS`
> di file ini lalu jalankan `docker compose up -d`. Tidak perlu mengedit kode Python
> atau HTML sama sekali.

---

### Langkah 3: Buat Sertifikat SSL (Cukup Dijalankan Sekali di Awal)
Jalankan skrip pembuat sertifikat otomatis yang telah disediakan. Skrip ini akan otomatis mendeteksi IP komputer Anda:

- **Jika Menggunakan Windows (PowerShell):**
  ```powershell
  powershell -ExecutionPolicy Bypass -File .\scripts\renew_ssl.ps1
  ```

- **Jika Menggunakan Linux / WSL Ubuntu:**
  ```bash
  chmod +x ./scripts/renew_ssl.sh
  ./scripts/renew_ssl.sh
  ```

*Output yang diharapkan:*
```text
========================================================
[*] Memperbarui Sertifikat SSL untuk IP/Host: 192.168.1.50
========================================================
[+] Sertifikat SSL berhasil dibuat/diperbarui:
    - Cert : .../caddy/certs/cert.pem
    - Key  : .../caddy/certs/key.pem
```

---

### Langkah 4: Jalankan Sistem dengan Docker Compose
Ketik perintah berikut untuk mendownload image dan menyalakan semua kontainer di latar belakang (*background*):

```cmd
docker compose up -d
```

*Output yang diharapkan:*
```text
[+] Running 5/5
 ✔ Container zm_db                  Started
 ✔ Container zoneminder             Started
 ✔ Container camera-dashboard       Started
 ✔ Container cctv_checker_service   Started
 ✔ Container caddy_proxy            Started
```

> **Catatan:** Pada saat pertama kali dijalankan, tunggu sekitar **1 sampai 2 menit** agar inisialisasi database ZoneMinder selesai sempurna.

---

### Langkah 5: Pastikan Semua Layanan Berjalan Normal
Ketik perintah berikut untuk melihat status kontainer:
```cmd
docker compose ps
```
Pastikan pada kolom **STATUS**, semua kontainer berstatus **`Up`** (bukan *Exited*):
- `caddy_proxy` (Port 80, 443 HTTPS, 9443 dashboard)
- `camera-dashboard` (port internal saja — diakses lewat `:9443`)
- `zoneminder` (port internal saja — diakses lewat `:443/zm/`)
- `cctv_checker_service` (tanpa port)
- `zm_db` (MariaDB untuk ZoneMinder, tanpa port — hanya network internal)

---

## 🌐 Cara Membuka Portal di Browser

### 1. Dari Komputer Ini Sendiri:
Buka browser (Google Chrome, Microsoft Edge, atau Mozilla Firefox), lalu ketik di bilah alamat:
```text
https://127.0.0.1/
```
atau:
```text
https://localhost/
```

### 2. Dari HP / Laptop Lain di Jaringan WiFi yang Sama:
Ketik alamat IP komputer server yang Anda dapatkan di langkah awal tadi:
```text
https://192.168.1.50/
```
*(Ganti `192.168.1.50` dengan IP komputer Anda).*

---

## ⚠️ Cara Melewati Peringatan SSL di Browser (Self-Signed Certificate)

Saat pertama kali membuka `https://`, browser akan memunculkan peringatan keamanan seperti:  
`Your connection is not private` (*Koneksi Anda tidak privat*).

**Hal ini 100% normal** karena sertifikat SSL dibuat sendiri (*self-signed*) untuk jaringan lokal, bukan dibeli dari pihak ketiga seperti Verisign/Google.

**Cara melewatinya:**
1. Klik tombol **Advanced** (Lanjutan).
2. Klik tautan **Proceed to 127.0.0.1 (unsafe)** atau **Lanjutkan ke 192.168.x.x (tidak aman)**.
3. Halaman web portal akan langsung terbuka dengan aman!

---

## 🎯 Panduan Menu & Fitur yang Tersedia

Setelah portal terbuka di `https://<IP_ANDA>/`, Anda akan melihat 5 menu utama:

| No | Nama Menu | Fungsi |
| :---: | :--- | :--- |
| **1** | **ZoneMinder Web Console** (`/zm/`) | Membuka antarmuka resmi bawaan ZoneMinder NVR untuk melihat rekaman, live view, dan setting kamera. *(Kredensial diatur di file `.env`, default: user `admin`, password `P@ssw0rd`)*. |
| **2** | **Kelola Monitor ZoneMinder** (`/zoneminder.html`) | Mengatur kamera yang sudah ada, mengedit nama/resolusi/fungsi, menyalakan/mematikan kamera (*Quick OFF*), **kontrol massal seluruh kamera** (aktifkan semua / matikan semua / pulihkan fungsi asli), dan mengatur CCTV Health Checker. |
| **3** | **Tambah Kamera Tunggal** (`/add_camera.html`) | Menambahkan 1 kamera baru secara cepat dengan memasukkan alamat RTSP stream kamera. |
| **4** | **Burst Add Massal** (`/burst.html`) | Mendaftarkan puluhan kamera sekaligus cukup dengan *copy-paste* daftar RTSP atau *upload* file Excel (.xlsx). |
| **5** | **Wall Dashboard** (`/wall`) | Menampilkan banyak kamera secara grid live. Pilih **seluruh kamera** atau **sebagian group** (bisa lebih dari satu group), lalu atur jumlah kolom, rasio, resolusi, dan FPS. Hanya kamera yang terlihat di layar yang dimuat, sehingga tidak membebani ZoneMinder. |

### Detail Menu 5: Wall Dashboard

**Langkah penggunaan:**
1. Dari portal, klik **Wall Dashboard (Grid Kamera)**, atau buka langsung `https://<IP_ANDA>/wall`.
2. Pilih salah satu opsi:
   - **Seluruh Kamera** — semua kamera yang terdaftar di ZoneMinder.
   - **Berdasarkan Group** — centang satu atau beberapa group sekaligus. Jumlah kamera yang akan tampil langsung terlihat di bagian bawah.
3. Klik **Buka Wall Dashboard**. Halaman grid live akan terbuka.

**Pengaturan di halaman grid:**

| Kontrol | Pilihan | Keterangan |
| :--- | :--- | :--- |
| **Kolom** | Auto, 1–10 | Jumlah kolom grid |
| **Rasio** | 16:9, 4:3, 1:1, 21:9 | Perbandingan sisi tiap kamera |
| **Resolusi** | 240, 320, 480, 640 px, Asli | Ukuran gambar; makin kecil makin ringan |
| **FPS** | 2, 5, 10, 15, Maks | Batas frame per detik; makin kecil makin hemat bandwidth |
| **Stream** | 4, 6, 9, 12, 16 | Jumlah stream yang berjalan bersamaan |

Indikator di kanan atas (`X kamera · live N · antre M`) menunjukkan berapa stream aktif dan berapa yang menunggu.

**Tips untuk 50–100 kamera:**
- Gunakan **Resolusi 240–320 px** dan **FPS 2–5**.
- Biarkan **Stream** di angka **6** (batas aman browser).
- Sortir dengan mengecilkan **Kolom** agar lebih banyak kamera terlihat tanpa membuka terlalu banyak stream.

**Akses langsung lewat URL** (bisa dijadikan *bookmark* atau layar kiosk):
```
https://<IP_ANDA>/wall/view?mode=all              # seluruh kamera
https://<IP_ANDA>/wall/view?mode=groups&groups=3,4 # group 3 dan 4
https://<IP_ANDA>/wall/view?mode=ids&ids=8,10,21   # kamera tertentu
```

### Detail Menu 2 (bagian): Kontrol Massal Seluruh Kamera

Di halaman `zoneminder.html`, tepat di atas tabel kamera ada baris **⚡ Kontrol Seluruh Kamera**:

| Tombol | Yang terjadi |
| :--- | :--- |
| **▶ Aktifkan Semua** | Semua kamera memakai mode fungsi dari dropdown di sebelahnya (Monitor / Modect / Record / Mocord / Nodect) |
| **↺ Pulihkan Fungsi Asli** | Tiap kamera kembali ke mode terakhir yang tercatat (`data/camera_functions.json`) |
| **⏹ Matikan Semua** | Semua kamera menjadi `None` — perekaman dan deteksi gerak berhenti |

**Langkah mematikan semua kamera sementara (misal saat maintenance jaringan):**
1. Klik **⏹ Matikan Semua**, lalu setujui konfirmasi.
2. Tunggu hingga muncul `Selesai: N berhasil, 0 gagal`.
3. Setelah maintenance selesai, klik **↺ Pulihkan Fungsi Asli** — kamera yang tadinya
   `Modect` akan kembali `Modect`, bukan seragam menjadi `Monitor`.

> Mengaktifkan/mematikan kamera **tidak menghapus** rekaman atau event yang sudah ada.
> Rekaman lama tetap utuh dan bisa diputar dari ZoneMinder Web Console.

### Detail Menu 2 (bagian): Kontrol Kamera Lewat URL Saja (anti-hang)

Kalau jumlah kamera sudah banyak (100+) dan Anda cemas tombol di halaman akan
menggantung, pakai alamat ini. Tidak perlu membuka halaman apa pun: cukup
tempel di address bar, hasilnya JSON ringkas.

Alamat ini butuh **token** supaya tidak bisa dipakai orang lain. Isi dulu di
`.env` (lihat `.env.example` bagian `FUNC_TOKEN`), contoh membuat nilai acak:

```cmd
python -c "import secrets;print(secrets.token_urlsafe(32))"
```

Lalu `docker compose up -d camera-dashboard` sekali saja supaya token terbaca.

| Tujuan | URL |
| :--- | :--- |
| **Matikan Capturing + Analysing + Recording** (kamera tetap terdaftar) | `https://<IP_ANDA>:9443/api/cameras/function?token=TOKEN&capture=None&analysis=None&record=None` |
| Hanya matikan **Capturing** (Analysing/Recording dibiarkan seperti sekarang) | `https://<IP_ANDA>:9443/api/cameras/function?token=TOKEN&capture=None` |
| Hanya matikan **Analysing** (CPU turun, rekaman jalan terus) | `https://<IP_ANDA>:9443/api/cameras/function?token=TOKEN&analysis=None` |
| Kamera tertentu saja (ID 5, 12, 40) | `https://<IP_ANDA>:9443/api/cameras/function?token=TOKEN&ids=5,12,40&capture=None&analysis=None&record=None` |
| **Lihat dulu** tanpa mengubah apa pun | `https://<IP_ANDA>:9443/api/cameras/function?token=TOKEN&capture=None&dryrun=1` |
| **Pulihkan** ke setelan sebelum dimatikan | `https://<IP_ANDA>:9443/api/cameras/function?token=TOKEN&restore=1` |
| Keterangan lengkap semua parameter + troubleshooting | lihat [`docs/HARD_RESET_URL.md`](docs/HARD_RESET_URL.md) |
| Kembalikan ke Modect penuh (deteksi gerak + rekam) | `https://<IP_ANDA>:9443/api/cameras/function?token=TOKEN&capture=Always&analysis=Always&record=OnMotion` |

Kenapa tidak menggantung walaupun kameranya banyak:

- Semua kamera dikirim **paralel** (default 8 sekaligus, ubah dengan `&pool=4`).
- Tiap kamera punya **batas waktu sendiri** (default 5 detik, ubah dengan
  `&timeout=8`). Kamera yang RTSP-nya macet dicatat `"error":"timeout"` dan
  pemrosesan lanjut ke kamera berikutnya.
- Jawabannya ringkas: `success_count`, `fail_count`, `failed`, `elapsed`.
  Contoh: 60 kamera dengan 6 kamera macet selesai **3,7 detik** (54 sukses,
  6 timeout) — sudah diuji, bukan perkiraan.

Parameter yang tidak disebut **tidak diubah**. Jadi `&capture=None` saja hanya
mematikan Capturing; setelan Analysing dan Recording tiap kamera tetap seperti
sebelumnya. Status **Enabled juga tidak disentuh**, sehingga kamera tetap
terdaftar di ZoneMinder dan mudah dihidupkan kembali.

> Catatan: `capture=None` menghentikan `zmc` (proses pembaca RTSP) tapi tidak
> menghapus monitor. Untuk benar-benar mengosongkan CPU saat uji beban,
> mematikan **Analysing** saja biasanya cukup — rekaman tetap berjalan dan
> tidak ada risiko lupa menghidupkan kembali.

### Detail Menu 2 (bagian): CCTV Health Checker

- **Status awal checker: NONAKTIF.** Setelah sistem dinyalakan, tidak ada
  pengecekan RTSP otomatis sampai Anda menekan **▶ Aktifkan Checker**.
- **Interval default: 600 detik (10 menit).** Ubah di kolom *Delay Interval
  Pengecekan* lalu klik **💾 Set Detik**.
- Tombol **⚡ Cek Semua Sekarang** tetap bisa dipakai kapan pun tanpa
  mengaktifkan mode otomatis.

---

## 🛠️ Perintah-Perintah Penting Command Prompt

Berikut daftar perintah yang sering Anda perlukan:

### 1. Menghentikan Sistem
Jika Anda ingin mematikan seluruh layanan:
```cmd
docker compose down
```

### 2. Menyalakan Kembali Sistem
```cmd
docker compose up -d
```

### 3. Membangun Ulang (*Rebuild*) Setelah Edit Kode
Jika Anda mengubah file Python atau konfigurasi:
```cmd
docker compose up -d --build
```
> Jika Anda mengubah daftar paket di `html_dashboard/requirements.txt` (misal menambah
> `waitress`), rebuild **wajib** dijalankan agar paket ikut terpasang.
> Perubahan file HTML/JS saja cukup di-refresh di browser tanpa rebuild.

### 4. Melihat Log Pemeriksaan Kamera (CCTV Checker)
Untuk memantau apakah checker sedang aktif memeriksa kamera RTSP:
```cmd
docker logs -f cctv_checker_service
```
*(Tekan `Ctrl + C` untuk keluar dari tampilan log).*

### 5. Melihat Log Caddy Reverse Proxy
```cmd
docker logs -f caddy_proxy
```

---

## 🔑 Informasi Akun & Port Default
- **ZoneMinder Login**: Username `admin`, Password `P@ssw0rd` *(atur di file `.env`)*
- **Port HTTPS Web Portal (ZoneMinder)**: `443` → `https://<IP_ANDA>/zm/`
- **Port Dashboard Manajemen**: `9443` → `https://<IP_ANDA>:9443/`
- **Port 8080 dan 8082 sudah TIDAK dipakai lagi.** Dulu keduanya membuka
  ZoneMinder dan dashboard langsung ke jaringan tanpa HTTPS dan tanpa login,
  sehingga bisa dipakai orang lain untuk melewati halaman login. Sekarang
  semua akses hanya lewat Caddy di dua port di atas.
- Untuk keperluan *debugging* di dalam server (bukan dari komputer lain):
  ```cmd
  docker exec camera-dashboard curl -s localhost:8080/healthz
  docker exec zoneminder curl -s localhost/zm/api/version.json
  ```

---

## 🧪 Memeriksa Kesehatan Kode Sebelum/Sesudah Perubahan

Dua skrip ini tidak mengubah apa pun, hanya melaporkan:

```cmd
python scripts/_syntax_check.py        # sintaks Python/HTML/JS + konsistensi .env
python scripts/_verify_func_url.py     # uji endpoint /api/cameras/function (tanpa Docker)
```

`_verify_func_url.py` memalsukan ZoneMinder, jadi aman dijalankan kapan saja —
tidak menyentuh kamera sungguhan. Butuh `pip install flask requests cryptography`
di komputer yang menjalankannya.

