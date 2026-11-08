#!/usr/bin/env python3
"""Uji otomatis pdfcomp: PDF teks+gambar, alpha, grayscale, raster, target-mb."""
import io
import json
import os
import random
import subprocess
import sys
import tempfile

import pymupdf
from PIL import Image, ImageDraw

PY = sys.executable
CLI = os.path.join(os.path.dirname(os.path.abspath(__file__)), "pdfcomp.py")
TMP = tempfile.mkdtemp(prefix="pdfcomp-test-")
FAILS = []


def check(name, cond, detail=""):
    print(("PASS " if cond else "FAIL ") + name + (f"  [{detail}]" if detail else ""))
    if not cond:
        FAILS.append(name)


def photo(w, h, seed=1):
    rnd = random.Random(seed)
    im = Image.new("RGB", (w, h))
    d = ImageDraw.Draw(im)
    for i in range(h):
        d.line([(0, i), (w, i)], fill=(i % 256, (i * 3) % 256, (i * 7) % 256))
    for _ in range(3000):
        x, y = rnd.randrange(w), rnd.randrange(h)
        d.ellipse([x, y, x + 6, y + 6], fill=(rnd.randrange(256), rnd.randrange(256), rnd.randrange(256)))
    buf = io.BytesIO()
    im.save(buf, "JPEG", quality=95)
    return buf.getvalue()


def alpha_png(w, h):
    im = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    d.ellipse([10, 10, w - 10, h - 10], fill=(200, 30, 30, 255))
    d.rectangle([0, 0, w // 4, h // 4], fill=(0, 0, 255, 255))
    buf = io.BytesIO()
    im.save(buf, "PNG")
    return buf.getvalue()


TEXT = ("Laporan contoh untuk uji kompresi PDF. " * 40 +
        "Angka 1234567890 harus tetap utuh setelah kompresi.")


def make_text_pdf(path, pages=4, with_alpha=True):
    doc = pymupdf.open()
    for i in range(pages):
        p = doc.new_page(width=595, height=842)          # A4
        p.insert_text((60, 70), f"Judul halaman {i + 1} - dokumen uji pdfcomp",
                      fontsize=16, fontname="helv")
        rc = pymupdf.Rect(60, 100, 535, 500)
        p.insert_image(rc, stream=photo(1600, 1200, seed=i))
        if with_alpha and i == 1:
            p.insert_image(pymupdf.Rect(60, 520, 260, 660), stream=alpha_png(900, 700))
        p.insert_textbox(pymupdf.Rect(60, 560, 535, 800), TEXT, fontsize=9)
    doc.save(path)
    doc.close()


def make_scan_pdf(path, pages=6):
    doc = pymupdf.open()
    for i in range(pages):
        p = doc.new_page(width=1280, height=1752)
        p.insert_image(p.rect, stream=photo(1280, 1752, seed=100 + i))
    doc.save(path)
    doc.close()


def run(args, expect=0):
    r = subprocess.run([PY, CLI] + args, capture_output=True, text=True)
    if expect is not None and r.returncode != expect:
        print(r.stdout[-3000:], r.stderr[-3000:])
    return r


def q(path):
    r = run([path, "--inspect", "--json"])
    return json.loads(r.stdout)


def n_images(path):
    """Gambar yang benar-benar dirujuk halaman (SMask/mask tidak dihitung)."""
    d = pymupdf.open(path)
    seen = set()
    for pno in range(d.page_count):
        for im in d.get_page_images(pno, full=True):
            seen.add(int(im[0]))
    d.close()
    return len(seen)


def text_of(path):
    d = pymupdf.open(path)
    t = "".join(p.get_text("text") for p in d)
    d.close()
    return t


# --- 1. PDF teks + gambar: teks harus utuh, gambar mengecil -------------------
src = os.path.join(TMP, "teks.pdf")
out = os.path.join(TMP, "teks.out.pdf")
make_text_pdf(src)
before = os.path.getsize(src)
r = run([src, "-o", out, "--max-px", "512", "--quality", "60", "--json"])
data = json.loads(r.stdout)
after = os.path.getsize(out)
check("1. exit 0", r.returncode == 0, f"rc={r.returncode}")
check("1. file mengecil >40%", after < before * 0.6, f"{before} -> {after}")
check("1. jumlah gambar sama", n_images(out) == n_images(src),
      f"{n_images(src)} -> {n_images(out)}")
check("1. teks utuh", text_of(out).strip() == text_of(src).strip(),
      f"{len(text_of(src))} -> {len(text_of(out))} char")
check("1. halaman sama", data["verify"]["pages_out"] == data["verify"]["pages_src"])
check("1. verifikasi OK", data["verify"]["ok"] is True, str(data["verify"]["warnings"]))
check("1. tanpa gambar gagal", data["images_failed"] == 0, str(data["images_failed"]))
check("1. hitungan gambar konsisten",
      data["images"] == data["images_changed"] + data["images_skipped"] + data["images_failed"],
      f"{data['images']} = {data['images_changed']}+{data['images_skipped']}+{data['images_failed']}")

# --- 2. gambar dengan alpha: tidak gagal, tercatat ---------------------------
stat_alpha = [s for s in json.loads(run([src, "-o", out, "--json"]).stdout)["stats"]]
check("2. alpha terdeteksi (>0)", any("alpha" in (s.get("note") or "") for s in stat_alpha),
      str([s["note"] for s in stat_alpha if s["note"]]))

# --- 3. grayscale lebih kecil dari warna -------------------------------------
g = os.path.join(TMP, "gray.pdf")
run([src, "-o", g, "--max-px", "512", "--quality", "60", "--gray"])
check("3. gray <= warna", os.path.getsize(g) <= after, f"{os.path.getsize(g)} vs {after}")

# --- 4. target-mb: berhenti saat target tercapai -----------------------------
sc = os.path.join(TMP, "scan.pdf")
target = os.path.join(TMP, "scan.target.pdf")
make_scan_pdf(sc, pages=8)
sz_scan = os.path.getsize(sc)
r = run([sc, "-o", target, "--preset", "web", "--target-mb", "2", "--json"], expect=None)
d = json.loads(r.stdout)
check("4. target 2 MB tercapai / exit 0-3", r.returncode in (0, 3), f"rc={r.returncode}")
check("4. ukuran <= 2 MB", os.path.getsize(target) <= 2 * 1024 * 1024,
      f"{os.path.getsize(target)} (dari {sz_scan})")
check("4. halaman utuh", pymupdf.open(target).page_count == pymupdf.open(sc).page_count)

# --- 5. mode raster ----------------------------------------------------------
ras = os.path.join(TMP, "scan.raster.pdf")
r = run([sc, "-o", ras, "--raster", "--max-px", "1000", "--quality", "65"])
check("5. raster exit 0", r.returncode == 0, r.stderr[-200:])
check("5. raster lebih kecil", os.path.getsize(ras) < sz_scan,
      f"{os.path.getsize(ras)} vs {sz_scan}")
check("5. raster halaman sama", pymupdf.open(ras).page_count == pymupdf.open(sc).page_count)

# --- 6. PDF tanpa gambar (vektor) tidak rusak --------------------------------
vec = os.path.join(TMP, "vektor.pdf")
vdoc = pymupdf.open()
vp = vdoc.new_page()
vp.insert_text((50, 500), "Hanya teks, tanpa gambar", fontsize=20)
vp.draw_circle((300, 400), 100)
vdoc.save(vec)
vdoc.close()
vout = os.path.join(TMP, "vektor.out.pdf")
r = run([vec, "-o", vout, "--max-px", "512"])
check("6. vektor exit 0", r.returncode == 0, r.stderr[-200:])
check("6. vektor teks utuh", text_of(vout).strip() == text_of(vec).strip())
check("6. vektor tetap bisa dibuka", pymupdf.open(vout).page_count == 1)

# --- 7. PDF terenkripsi tanpa password -> error yang jelas -------------------
enc = os.path.join(TMP, "enc.pdf")
edoc = pymupdf.open()
edoc.new_page().insert_text((50, 500), "rahasia")
edoc.save(enc, encryption=pymupdf.PDF_ENCRYPT_AES_256, user_pw="pw", owner_pw="pw")
edoc.close()
r = run([enc, "-o", os.path.join(TMP, "enc.out.pdf")], expect=None)
check("7. tanpa password -> gagal", r.returncode != 0 and "password" in (r.stdout + r.stderr).lower(),
      f"rc={r.returncode}")
r = run([enc, "-o", os.path.join(TMP, "enc.out.pdf"), "--password", "pw"], expect=0)
check("7. password benar -> sukses", r.returncode == 0 and
      text_of(os.path.join(TMP, "enc.out.pdf")).strip() == "rahasia")

# --- 8. pandangan kualitas: render halaman sebelum/sesudah -------------------
a = pymupdf.open(src)
b = pymupdf.open(out)
pa = a[0].get_pixmap(dpi=110)
pb = b[0].get_pixmap(dpi=110)
a.close(); b.close()
Image.frombytes("RGB", (pa.width, pa.height), pa.samples).save(os.path.join(TMP, "p1_before.png"))
Image.frombytes("RGB", (pb.width, pb.height), pb.samples).save(os.path.join(TMP, "p1_after.png"))

print(f"\nhasil uji di: {TMP}")
print(f"GAGAL: {len(FAILS)}" + (f" -> {FAILS}" if FAILS else " (semua lulus)"))
sys.exit(1 if FAILS else 0)