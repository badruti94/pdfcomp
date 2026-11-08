# pdfcomp — kompres PDF dengan mengecilkan gambarnya

Program CLI untuk memperkecil file PDF: setiap gambar di dalam PDF diekstrak,
di-downscale (mis. sisi panjang 2048 px → 512 px), di-encode ulang jadi JPEG
kualitas rendah, lalu **disuntikkan kembali ke posisi objek yang sama**. Teks,
vektor, link, dan ukuran halaman tidak berubah — jadi hasilnya tetap PDF normal,
bukan hasil scan ulang.

Contoh nyata dari mesin ini (PDF komik/scan 42 halaman, 1 gambar JPEG 1280×1752
per halaman):

| preset            | max sisi panjang | JPEG | hasil    | hemat  |
|-------------------|------------------|------|----------|--------|
| asli              | 1280 px          | —    | 20,0 MB  | —      |
| `--preset web`    | 1024 px          | 70   | 5,5 MB   | -73 %  |
| `--preset small`  | 768 px           | 65   | 3,2 MB   | -84 %  |
| `--preset tiny`   | 512 px           | 60   | 1,5 MB   | -92 %  |
| `--target-mb 1.5` | 520 px (auto)    | 48   | 1,4 MB   | -93 %  |

Waktu proses: **±1,2 detik** untuk satu pass (42 gambar), ±7 detik untuk
`--target-mb` (6 percobaan bertingkat + refine).

## Isi paket

| file                    | fungsi |
|-------------------------|--------|
| `pdfcomp.py`            | program utama (PyMuPDF + Pillow) |
| `pdfcomp-wrapper.sh`    | pembungkus `pdfcomp` untuk sandbox (pakai venv bila ada) |
| `test_pdfcomp.py`       | 22 assertion uji otomatis (teks utuh, alpha, target, raster, enkripsi) |
| `install-instabox.sh`   | pemasang idempoten ke sandbox instabox |

## Pasang di sandbox instabox

```bash
cd ~/pdfcomp
./install-instabox.sh          # sandbox bernama "dev"
./install-instabox.sh namabox  # sandbox lain
```

Skrip itu membuat `/data/home/bin`, mengunggah `pdfcomp.py` + pembungkus,
membuat venv `/data/home/.venv`, lalu memasang `pymupdf` dan `pillow`.
Karena `/data/home/bin` sudah ada di `PATH` sandbox, perintah `pdfcomp` langsung
bisa dipakai dari shell mana pun di dalam sandbox.

Pakai dari luar tanpa masuk shell:

```bash
instabox exec dev -- 'cd /data/home/work && pdfcomp file.pdf --preset tiny -o file.kecil.pdf'
instabox pull dev /data/home/work/file.kecil.pdf .
```

## Pemakaian

```bash
pdfcomp in.pdf                              # preset web (1024 px, q70)
pdfcomp in.pdf -o out.pdf --max-px 512 --quality 60
pdfcomp in.pdf --preset tiny                # = 512 px, q60
pdfcomp in.pdf --target-mb 1.5              # cari otomatis setting terbaik ≤ 1.5 MB
pdfcomp in.pdf --inspect                    # laporan isi: gambar, ukuran, dpi
pdfcomp in.pdf --gray --preset small        # hitam-putih (paling kecil)
pdfcomp scan.pdf --raster --max-px 1000     # render ulang halaman (teks hilang)
pdfcomp in.pdf --json                       # ringkasan mesin (untuk skrip)
```

Preset: `hq` 1600/q80, `screen` 1400/q75, `web` 1024/q70, `small` 768/q65,
`tiny` 512/q60, `micro` 384/q50. `--max-px`/`--quality` menimpa preset.

Opsi penting:

- `--max-px N` — sisi **panjang** gambar maksimum dalam px (2048 → 512, dsb).
  Gambar yang lebih kecil tidak pernah diperbesar.
- `--quality N` — kualitas JPEG 1–95.
- `--target-mb X` — cari setting: mulai dari preset, turun bertahap (sisi ×0,78,
  kualitas −8) sampai file ≤ X MB, lalu **naik lagi** (`--refine`, default 2
  langkah) untuk mendapatkan kualitas terbaik yang masih masuk target.
- `--steps N` — jumlah percobaan penurunan (default 4).
- `--gray` — konversi ke grayscale; biasanya 20–40 % lebih kecil lagi.
- `--raster` — tiap halaman dirender jadi satu JPEG. Untuk PDF yang isinya
  memang gambar semua; teks tidak bisa di-copy/Dicari lagi.
- `--min-bytes`, `--min-gain` — ambang gambar kecil dan ambang "tidak ada
  gunanya" (default: lewati bila hasil ≥97 % ukuran asli).
- `--password` — untuk PDF terenkripsi.
- `--no-verify` — lewati tahap verifikasi (lebih cepat).
- `--objstms` — object stream PDF 1.5+ (sedikit lebih kecil, kompatibilitas
  pembaca lama bisa berkurang).

Exit code: `0` sukses, `1` gagal, `3` sukses tapi `--target-mb` tidak tercapai.

## Cara kerjanya

1. **Analisa** (`--inspect` memakai jalur yang sama): memindai xref, mengumpulkan
   semua objek `/Subtype /Image`, ukuran byte, halaman pemakai, dan perkiraan dpi.
   Tidak men-decode gambar (penting: `page.get_image_info()` men-decode dan butuh
   ±1 detik per gambar pada scan 1280×1752 — 42 halaman jadi 40 detik).
2. **Encode**: tiap gambar di-`extract_image`, diratakan (CMYK→RGB, PNG/alpha→
   putih memakai SMask aslinya), di-resize LANCZOS ke `--max-px`, lalu di-encode
   JPEG (`optimize`, subsampling menyesuaikan kualitas).
3. **Suntik balik**: `update_stream(xref, jpeg, compress=False)` + key
   `/Filter /DCTDecode`, `/Width`, `/Height`, `/ColorSpace`, dan pembuangan
   `/SMask`, `/Mask`, `/Decode`, `/DecodeParms`. Referensi gambar dari halaman
   tidak disentuh, jadi teks/vektor/geometri tetap utuh. Ditulis sekali dengan
   `garbage=4, deflate, clean=True` supaya objek mati (SMask lama, gambar
   pengganti) ikut dibuang.
4. **Verifikasi**: file hasil dibuka ulang, jumlah halaman dibandingkan, jumlah
   karakter teks dibandingkan, 3 halaman (awal/tengah/akhir) dirender dan
   dibandingkan secara piksel (mean abs diff 0–255), lalu dilaporkan.
5. **Waktu per tahap** selalu dicetak: analisa / encode / simpan / verifikasi / total.

## Uji

```bash
# di sandbox
/data/home/.venv/bin/python /data/home/bin/test_pdfcomp.py
```

Cakupan: teks tetap utuh, jumlah & ukuran gambar, konsistensi hitungan,
alpha (SMask) diratakan ke putih, grayscale lebih kecil, `--target-mb`,
mode `--raster`, PDF vektor tanpa gambar, PDF terenkripsi (dengan/tanpa
password).

## Batasan

- Gambar di-*replace*, bukan dihapus: PDF yang isinya teks/vektor murni hampir
  tidak menyusut (program akan memberi saran `--raster`).
- `--raster` menghilangkan teks yang bisa dicari, link, dan anotasi.
- Halaman yang sama memakai gambar yang sama → tetap satu objek (tidak diduplikasi).
- JPEG 1-bit/mask (SMask) tidak diproses sendiri; alpha diratakan ke putih pada
  gambar induknya.
- PDF terenkripsi dengan password kosong tidak bisa diproses.

## Mesin lokal

Butuh `pymupdf` + `pillow`:

```bash
python3 -m venv ~/.venv-pdfcomp && ~/.venv-pdfcomp/bin/pip install pymupdf pillow
~/.venv-pdfcomp/bin/python pdfcomp.py in.pdf --target-mb 1.5
```