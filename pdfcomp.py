#!/usr/bin/env python3
"""pdfcomp - kompres PDF dengan mengecilkan & meng-encode ulang gambar di dalamnya.

Mode kerja:
  in-place (default) : setiap gambar (xref) di-decode, di-downscale ke sisi panjang
                       --max-px, lalu di-encode ulang sebagai JPEG hasilnya
                       disuntikkan kembali ke xref yang sama. Teks, vektor, link,
                       anotasi dan geometri halaman tetap utuh.
  raster             : setiap halaman dirender jadi satu JPEG (teks hilang).
                       Dipakai untuk PDF hasil scan yang isinya memang gambar semua.

Contoh:
  pdfcomp in.pdf                                   # preset web: sisi panjang 1024, q70
  pdfcomp in.pdf -o out.pdf --max-px 512 --quality 60
  pdfcomp in.pdf --preset tiny -o kecil.pdf        # 512px, q60
  pdfcomp in.pdf --target-mb 1.5 -o kecil.pdf      # cari setting paling ringan <= 1.5 MB
  pdfcomp in.pdf --inspect                         # laporan isi PDF saja
  pdfcomp in.pdf --raster --max-px 1000            # render ulang halaman (scan)

Keluar: 0 sukses, 1 gagal, 3 sukses tapi target ukuran tidak tercapai.
"""

from __future__ import annotations

import argparse
import io
import json
import os
import sys
import time
from dataclasses import dataclass

try:
    import pymupdf
except ImportError:  # pymupdf lama hanya punya nama fitz
    import fitz as pymupdf  # type: ignore

from PIL import Image, ImageChops, ImageStat

# sisi panjang (px), kualitas JPEG
PRESETS = {
    "hq":     (1600, 80),
    "screen": (1400, 75),
    "web":    (1024, 70),
    "small":  (768, 65),
    "tiny":   (512, 60),
    "micro":  (384, 50),
}


# --------------------------------------------------------------------------- util

def human(n: float | int | None) -> str:
    if n is None:
        return "-"
    v = float(n)
    for unit in ("B", "KB", "MB", "GB"):
        if abs(v) < 1024 or unit == "GB":
            return f"{v:.0f} B" if unit == "B" else f"{v:.1f} {unit}"
        v /= 1024.0
    return f"{v:.1f} GB"


def pct(before: int, after: int) -> str:
    if not before:
        return "-"
    return f"{(after - before) / before * 100:+.1f}%"


@dataclass
class Stats:
    xref: int
    page: int
    width: int
    height: int
    new_width: int = 0
    new_height: int = 0
    before: int = 0
    after: int = 0
    dpi: float = 0.0
    status: str = "ok"          # ok | skip | error
    note: str = ""


# ------------------------------------------------------------------ image helpers

def flatten(im: Image.Image, gray: bool) -> Image.Image:
    """Bawa semua mode PIL ke RGB/L yang aman untuk JPEG (alpha diratakan ke putih)."""
    mode = im.mode
    if mode in ("RGBA", "LA", "PA") or (mode == "P" and "transparency" in im.info):
        if mode != "RGBA":
            im = im.convert("RGBA")
        bg = Image.new("RGB", im.size, (255, 255, 255))
        bg.paste(im, mask=im.split()[-1])
        im = bg
    elif mode == "CMYK":
        im = im.convert("RGB")
    elif mode in ("1", "P", "RGBX", "RGBa", "La"):
        im = im.convert("RGB")
    elif mode in ("I", "I;16", "I;16B", "F"):
        im = im.convert("L")
    elif mode not in ("RGB", "L"):
        im = im.convert("RGB")
    if gray and im.mode != "L":
        im = im.convert("L")
    return im


def encode_jpeg(im: Image.Image, quality: int) -> bytes:
    buf = io.BytesIO()
    im.save(buf, "JPEG", quality=quality, optimize=True, progressive=False,
            subsampling=1 if quality >= 60 else 2)
    return buf.getvalue()


def write_image(doc, xref: int, data: bytes, w: int, h: int, mode: str) -> None:
    """Ganti isi xref gambar dengan JPEG mentah tanpa menyentuh referensi objek."""
    doc.update_stream(xref, data, compress=False)
    keys = (
        ("Type", "/XObject"),
        ("Subtype", "/Image"),
        ("Width", str(w)),
        ("Height", str(h)),
        ("BitsPerComponent", "8"),
        ("ColorSpace", "/DeviceGray" if mode == "L" else "/DeviceRGB"),
        ("Filter", "/DCTDecode"),
    )
    for k, v in keys:
        doc.xref_set_key(xref, k, v)
    # key yang tidak relevan / berbahaya setelah diganti JPEG
    for k in ("SMask", "Mask", "Decode", "DecodeParms", "Intent", "Alternates",
              "ColorTransform", "ImageMask", "Matte", "SMaskInData"):
        try:
            doc.xref_set_key(xref, k, "null")
        except Exception:
            pass


def _int_key(doc, xref: int, key: str, default: int = 0) -> int:
    try:
        v = doc.xref_get_key(xref, key)[1]
        return int(v)
    except Exception:
        return default


def _xref_ref(doc, xref: int, key: str) -> int:
    """Nilai sebuah key referensi objek ('144 0 R') -> 144 (atau 0)."""
    try:
        v = doc.xref_get_key(xref, key)[1] or ""
    except Exception:
        return 0
    try:
        return int(v.split()[0])
    except Exception:
        return 0


def collect_images(doc) -> dict[int, dict]:
    """xref -> {w,h,pages,bytes,page_width} untuk semua gambar (tanpa decode).

    Catatan penting: page.get_image_info() akan men-decode setiap gambar
    (~1s/gambar pada scan 1280x1752), jadi pemindaian di sini hanya memakai
    pembacaan dict objek + daftar resource halaman.
    """
    pages_of: dict[int, list[int]] = {}
    width_of: dict[int, float] = {}
    for pno in range(doc.page_count):
        try:
            for im in doc.get_page_images(pno, full=True):
                pages_of.setdefault(int(im[0]), []).append(pno + 1)
                width_of.setdefault(int(im[0]), doc[pno].rect.width)
        except Exception:
            continue

    recs: dict[int, dict] = {}
    for xref in range(1, doc.xref_length()):
        try:
            if doc.xref_get_key(xref, "Subtype")[1] != "/Image":
                continue
        except Exception:
            continue
        w = _int_key(doc, xref, "Width")
        h = _int_key(doc, xref, "Height")
        if not w or not h:
            continue
        try:
            raw = len(doc.xref_stream_raw(xref) or b"")
        except Exception:
            raw = 0
        recs[xref] = {"xref": xref, "w": w, "h": h, "bytes": raw,
                      "pages": pages_of.get(xref, []),
                      "page_width": width_of.get(xref, 0.0),
                      "smask": _xref_ref(doc, xref, "SMask"),
                      "is_mask": False}
    # objek yang dipakai sebagai alpha mask milik gambar lain: jangan diproses
    # sendiri, tapi ikut diratakan ke putih bersama induknya.
    for xref, r in recs.items():
        if r["smask"] and r["smask"] in recs:
            recs[r["smask"]]["is_mask"] = True
            recs[r["smask"]]["mask_of"] = xref
    return recs


def shrink_one(doc, xref: int, opt, rec: dict) -> Stats:
    before = rec["bytes"]
    try:
        info = doc.extract_image(xref)
    except Exception as e:  # noqa: BLE001
        return Stats(xref, 0, rec["w"], rec["h"], before=before, after=before,
                     status="error", note=f"extract: {e}")

    w, h = int(info.get("width") or rec["w"]), int(info.get("height") or rec["h"])
    st = Stats(xref, 0, w, h, before=before, after=before)
    if rec.get("page_width"):
        st.dpi = w / (rec["page_width"] / 72.0)

    if not w or not h:
        st.status, st.note = "skip", "tanpa dimensi"
        return st
    if int(info.get("bpc") or 8) < 8 or not info.get("colorspace"):
        st.status, st.note = "skip", "mask/1-bit"
        return st

    long_side = max(w, h)
    if long_side <= opt.max_px and before <= opt.min_bytes:
        st.status, st.note = "skip", "sudah kecil"
        return st

    try:
        im = Image.open(io.BytesIO(info["image"]))
        im.load()
    except Exception as e:  # noqa: BLE001
        st.status, st.note = "error", f"decode: {e}"
        return st

    had_alpha = im.mode in ("RGBA", "LA", "PA") or "transparency" in im.info
    mask_xref = int(info.get("smask") or rec.get("smask") or 0)
    if mask_xref:
        # PNG/alpha disimpan PDF sebagai gambar + SMask terpisah: ratakan ke putih
        # supaya area transparan tidak jadi hitam setelah SMask dibuang.
        try:
            sm = doc.extract_image(mask_xref)
            mask = Image.open(io.BytesIO(sm["image"])).convert("L")
            base = im.convert("RGB")
            if mask.size != base.size:
                mask = mask.resize(base.size)
            bg = Image.new("RGB", base.size, (255, 255, 255))
            bg.paste(base, mask=mask)
            im = bg
            had_alpha = True
        except Exception:
            pass

    im = flatten(im, opt.gray)
    notes = []
    if had_alpha:
        notes.append("alpha -> putih")
    if opt.gray and im.mode == "L":
        notes.append("grayscale")

    if long_side > opt.max_px:
        scale = opt.max_px / long_side
        nw = max(1, round(w * scale))
        nh = max(1, round(h * scale))
        im = im.resize((nw, nh), Image.Resampling.LANCZOS, reducing_gap=3.0)

    try:
        data = encode_jpeg(im, opt.quality)
    except Exception as e:  # noqa: BLE001
        st.status, st.note = "error", f"encode: {e}"
        return st

    if len(data) >= before * opt.min_gain:
        st.status, st.note = "skip", "; ".join(notes + ["tidak lebih kecil"])
        return st

    write_image(doc, xref, data, im.width, im.height, im.mode)
    st.new_width, st.new_height, st.after = im.width, im.height, len(data)
    st.note = "; ".join(notes)
    return st


# ----------------------------------------------------------------------- passes

def pass_inplace(src: str, dst: str, opt, max_px: int, quality: int) -> dict:
    t0 = time.perf_counter()
    doc = pymupdf.open(src)
    if doc.needs_pass and not opt.password:
        raise SystemExit("PDF terenkripsi: butuh --password")
    if doc.needs_pass:
        if not doc.authenticate(opt.password):
            raise SystemExit("password salah")

    recs = collect_images(doc)
    doc0_pages = doc.page_count
    t_analyze = time.perf_counter()

    stats: list[Stats] = []
    for xref in sorted(recs):
        r = recs[xref]
        if r.get("is_mask"):
            s = Stats(xref, 0, r["w"], r["h"], before=r["bytes"], after=r["bytes"],
                      status="skip", note=f"alpha mask dari xref {r.get('mask_of')}")
        else:
            s = shrink_one(doc, xref, opt, r)
        s.page = r["pages"][0] if r["pages"] else 0
        stats.append(s)
    t_encode = time.perf_counter()

    doc.save(dst, garbage=4, deflate=True, deflate_images=True, deflate_fonts=True,
             clean=True, use_objstms=opt.objstms)
    doc.close()
    t_save = time.perf_counter()

    return {
        "mode": "in-place", "max_px": max_px, "quality": quality,
        "pages": doc0_pages, "images": len(recs), "stats": stats,
        "t_analyze": t_analyze - t0, "t_encode": t_encode - t_analyze,
        "t_save": t_save - t_encode,
    }


def pass_raster(src: str, dst: str, opt, max_px: int, quality: int) -> dict:
    t0 = time.perf_counter()
    sdoc = pymupdf.open(src)
    if sdoc.needs_pass and not sdoc.authenticate(opt.password or ""):
        raise SystemExit("PDF terenkripsi: butuh --password yang benar")
    out = pymupdf.open()
    stats: list[Stats] = []
    t_analyze = time.perf_counter()

    for pno, page in enumerate(sdoc, start=1):
        rect = page.rect
        long_pt = max(rect.width, rect.height) or 1.0
        dpi = opt.raster_dpi or max(48, int(round(max_px / (long_pt / 72.0))))
        pix = page.get_pixmap(dpi=dpi, alpha=False)
        im = Image.frombytes("RGB", (pix.width, pix.height), pix.samples)
        im = flatten(im, opt.gray)
        if max(im.size) > max_px:
            sc = max_px / max(im.size)
            im = im.resize((max(1, round(im.width * sc)), max(1, round(im.height * sc))),
                           Image.Resampling.LANCZOS, reducing_gap=3.0)
        data = encode_jpeg(im, quality)
        np_ = out.new_page(width=rect.width, height=rect.height)
        np_.insert_image(np_.rect, stream=data)
        stats.append(Stats(0, pno, pix.width, pix.height, im.width, im.height,
                           before=0, after=len(data), dpi=dpi))
    t_encode = time.perf_counter()
    out.save(dst, garbage=4, deflate=True)
    out.close()
    sdoc.close()
    t_save = time.perf_counter()
    return {"mode": "raster", "max_px": max_px, "quality": quality, "pages": len(stats),
            "images": 0, "stats": stats, "t_analyze": t_analyze - t0,
            "t_encode": t_encode - t_analyze, "t_save": t_save - t_encode}


# ---------------------------------------------------------------------- verify

def verify(src: str, dst: str, opt) -> dict:
    t = time.perf_counter()
    res: dict = {"ok": True, "warnings": []}
    try:
        a = pymupdf.open(src)
        if a.needs_pass:
            pw = getattr(opt, "password", None) or ""
            if not a.authenticate(pw):
                return {"ok": False, "warnings": [f"tidak bisa membuka sumber (enkripsi)"],
                        "seconds": time.perf_counter() - t}
        b = pymupdf.open(dst)
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "warnings": [f"output tidak bisa dibuka: {e}"],
                "seconds": time.perf_counter() - t}

    res["pages_src"], res["pages_out"] = a.page_count, b.page_count
    if a.page_count != b.page_count:
        res["ok"] = False
        res["warnings"].append(f"jumlah halaman berubah {a.page_count} -> {b.page_count}")

    text_src = text_out = 0
    for i in range(min(a.page_count, b.page_count)):
        text_src += len(a[i].get_text("text").strip())
        text_out += len(b[i].get_text("text").strip())
    res["text_src"], res["text_out"] = text_src, text_out
    if text_src and text_out < text_src * 0.9:
        res["warnings"].append(f"teks berkurang {text_src} -> {text_out} char")

    n = min(a.page_count, b.page_count)
    samples = sorted({0, n // 2, n - 1}) if n else []
    diffs, checked = [], 0
    for i in samples:
        try:
            pa = a[i].get_pixmap(dpi=36, alpha=False)
            pb = b[i].get_pixmap(dpi=36, alpha=False)
            ia = Image.frombytes("RGB", (pa.width, pa.height), pa.samples).convert("L")
            ib = Image.frombytes("RGB", (pb.width, pb.height), pb.samples).convert("L")
            if ia.size != ib.size:
                ib = ib.resize(ia.size)
            diffs.append(ImageStat.Stat(ImageChops.difference(ia, ib)).mean[0])
            checked += 1
        except Exception as e:  # noqa: BLE001
            res["ok"] = False
            res["warnings"].append(f"halaman {i + 1} gagal render: {e}")
    res["pages_checked"] = checked
    res["mean_diff"] = round(sum(diffs) / len(diffs), 2) if diffs else None
    res["seconds"] = time.perf_counter() - t
    a.close()
    b.close()
    return res


# ------------------------------------------------------------------- inspect

def inspect(path: str, password: str | None) -> dict:
    doc = pymupdf.open(path)
    if doc.needs_pass and not doc.authenticate(password or ""):
        raise SystemExit("PDF terenkripsi: butuh --password yang benar")
    recs = collect_images(doc)
    rows = []
    text_chars = 0
    for pno in range(doc.page_count):
        text_chars += len(doc[pno].get_text("text").strip())
    total_img = 0
    for xref in sorted(recs):
        r = recs[xref]
        total_img += r["bytes"]
        dpi = (r["w"] / (r["page_width"] / 72.0)) if r.get("page_width") else 0
        rows.append({"xref": xref, "page": r["pages"][0] if r["pages"] else 0,
                     "uses": len(r["pages"]), "w": r["w"], "h": r["h"],
                     "bytes": r["bytes"], "dpi": round(dpi, 1)})
    size = os.path.getsize(path)
    page_count = doc.page_count
    doc.close()
    return {"path": path, "size": size, "page_count": page_count,
            "rows": rows, "image_bytes": total_img, "text_chars": text_chars}


# ----------------------------------------------------------------------- main

def parse_args(argv=None):
    p = argparse.ArgumentParser(
        prog="pdfcomp", description="Kompres PDF: downscale + re-encode gambar di dalamnya.")
    p.add_argument("input")
    p.add_argument("-o", "--output", help="file hasil (default: <nama>.compressed.pdf)")
    p.add_argument("--preset", choices=sorted(PRESETS), default=None,
                   help="preset sisi-panjang/kualitas (default: web = 1024px, q70)")
    p.add_argument("--max-px", type=int, default=None,
                   help="sisi panjang maksimum gambar dalam px (contoh: 512)")
    p.add_argument("--quality", type=int, default=None, help="kualitas JPEG 1-95 (default 70)")
    p.add_argument("--target-mb", type=float, default=None,
                   help="cari setting paling ringan sampai ukuran file <= nilai ini (MB)")
    p.add_argument("--steps", type=int, default=4,
                   help="jumlah percobaan saat --target-mb dipakai (default 4)")
    p.add_argument("--refine", type=int, default=2,
                   help="setelah target tercapai, naikkan lagi kualitasnya (default 2 langkah)")
    p.add_argument("--gray", action="store_true", help="konversi ke grayscale (lebih kecil)")
    p.add_argument("--min-bytes", type=int, default=20000,
                   help="gambar di bawah byte ini dilewati bila resolusi sudah cukup")
    p.add_argument("--min-gain", type=float, default=0.97,
                   help="hanya tulis bila hasil < rasio ini x ukuran asli (default 0.97)")
    p.add_argument("--raster", action="store_true", help="render ulang tiap halaman (teks hilang)")
    p.add_argument("--raster-dpi", type=int, default=None, help="DPI tetap untuk mode raster")
    p.add_argument("--objstms", action="store_true", help="pakai object stream (PDF 1.5+, lebih kecil)")
    p.add_argument("--password", default=None)
    p.add_argument("--no-verify", action="store_true")
    p.add_argument("--inspect", action="store_true", help="hanya tampilkan isi PDF")
    p.add_argument("--json", action="store_true", help="ringkasan dalam JSON")
    return p.parse_args(argv)


def resolve_settings(a):
    if a.max_px and a.quality:
        return a.max_px, a.quality
    preset_px, preset_q = PRESETS[a.preset or "web"]
    return a.max_px or preset_px, a.quality or preset_q


def ladder(max_px: int, quality: int, steps: int):
    out, px, q = [], max_px, quality
    for _ in range(max(1, steps)):
        out.append((px, q))
        px = max(200, int(round(px * 0.78)))
        q = max(35, q - 8)
    return out


def main(argv=None) -> int:
    a = parse_args(argv)
    if a.inspect:
        info = inspect(a.input, a.password)
        if a.json:
            print(json.dumps(info, indent=2))
            return 0
        print(f"{a.input}  {human(info['size'])}  {info['page_count']} halaman  "
              f"{len(info['rows'])} gambar dipakai")
        print(f"{'xref':>6} {'hal':>4} {'pakai':>5} {'piksel':>12} {'dpi':>6} {'ukuran':>10}")
        for r in sorted(info["rows"], key=lambda x: -x["bytes"])[:40]:
            print(f"{r['xref']:>6} {r['page']:>4} {r['uses']:>5} "
                  f"{r['w']}x{r['h']:>6} {r['dpi']:>6.0f} {human(r['bytes']):>10}")
        if len(info["rows"]) > 40:
            print(f"... {len(info['rows']) - 40} gambar lain")
        print(f"total byte gambar {human(info['image_bytes'])} / file {human(info['size'])}"
              f" | teks {info['text_chars']} char")
        return 0

    if not os.path.isfile(a.input):
        print(f"pdfcomp: file tidak ada: {a.input}", file=sys.stderr)
        return 1

    out = a.output or (os.path.splitext(a.input)[0] + ".compressed.pdf")
    max_px, quality = resolve_settings(a)
    src_size = os.path.getsize(a.input)
    attempts = ladder(max_px, quality, a.steps) if a.target_mb else [(max_px, quality)]
    target = int(a.target_mb * 1024 * 1024) if a.target_mb else None

    tmpdir = os.path.dirname(os.path.abspath(out)) or "."
    timings: list[dict] = []
    tried: list[dict] = []

    def attempt(px: int, q: int) -> dict:
        tmp = os.path.join(tmpdir, f".pdfcomp-{px}-{q}.tmp.pdf")
        a.max_px, a.quality = px, q          # nilai yang sudah pasti (preset/flag)
        t = time.perf_counter()
        res = (pass_raster if a.raster else pass_inplace)(a.input, tmp, a, px, q)
        size = os.path.getsize(tmp)
        res["size"] = size
        res["seconds"] = time.perf_counter() - t
        timings.append({"max_px": px, "quality": q, "size": size,
                        "seconds": round(res["seconds"], 3)})
        return {"size": size, "tmp": tmp, "run": res, "px": px, "q": q}

    chosen = None
    for px, q in attempts:
        r = attempt(px, q)
        tried.append(r)
        if target is None or r["size"] <= target:
            chosen = r
            break
    if chosen is None:                       # target tidak tercapai: pakai terkecil
        chosen = min(tried, key=lambda x: x["size"])

    # Target tercapai tapi terlalu kecil? naikkan lagi kualitas di antara percobaan
    # terakhir yang meleset (fail) dan yang masuk target (ok), pilih yang terbesar.
    if target is not None and chosen["size"] <= target and a.refine:
        fails = [t for t in tried if t["size"] > target]
        ok = chosen
        for _ in range(a.refine):
            if not fails:
                break
            f = min(fails, key=lambda x: x["size"])          # paling dekat dari atas
            px_m = int(round((f["px"] + ok["px"]) / 2))
            q_m = int(round((f["q"] + ok["q"]) / 2))
            if (px_m, q_m) in {(t["px"], t["q"]) for t in tried}:
                break
            r = attempt(px_m, q_m)
            tried.append(r)
            if r["size"] <= target and r["size"] > ok["size"]:
                ok = r
            elif r["size"] > target:
                fails.append(r)
        chosen = ok

    for t in tried:
        if t is not chosen and os.path.exists(t["tmp"]):
            try:
                os.remove(t["tmp"])
            except OSError:
                pass

    size, tmp, run, px, q = chosen["size"], chosen["tmp"], chosen["run"], chosen["px"], chosen["q"]
    os.replace(tmp, out)

    stats = run["stats"]
    ok_stats = [s for s in stats if s.status == "ok"]
    skipped = [s for s in stats if s.status == "skip"]
    failed = [s for s in stats if s.status == "error"]
    img_before = sum(s.before for s in stats)
    img_after = sum(s.after for s in ok_stats) + sum(s.before for s in stats if s.status != "ok")

    ver = {} if a.no_verify else verify(a.input, out, a)
    total = sum(t_["seconds"] for t_ in timings) + ver.get("seconds", 0.0)

    summary = {
        "input": a.input, "output": out, "mode": run["mode"],
        "settings": {"max_px": px, "quality": q, "gray": a.gray},
        "size_before": src_size, "size_after": size,
        "images": len(stats), "images_changed": len(ok_stats),
        "images_skipped": len(skipped), "images_failed": len(failed),
        "image_bytes_before": img_before, "image_bytes_after": img_after,
        "target_bytes": target, "target_met": (size <= target) if target else None,
        "attempts": timings, "timings": {
            "analyze": round(run["t_analyze"], 3), "encode": round(run["t_encode"], 3),
            "save": round(run["t_save"], 3), "verify": round(ver.get("seconds", 0), 3),
            "total": round(total, 2),
        },
        "verify": ver,
    }

    if a.json:
        summary["stats"] = [s.__dict__ for s in stats]
        print(json.dumps(summary, indent=2))
    else:
        print(f"pdfcomp  {a.input} -> {out}")
        print(f"mode {run['mode']} | max-px {px} | q{q}" + (" | gray" if a.gray else ""))
        print(f"halaman {run['pages'] or '-'} | gambar {len(stats)}: "
              f"diubah {len(ok_stats)}, dilewati {len(skipped)}, gagal {len(failed)}")
        print(f"byte gambar   {human(img_before)} -> {human(img_after)}  ({pct(img_before, img_after)})")
        print(f"ukuran file   {human(src_size)} -> {human(size)}  ({pct(src_size, size)})")
        if target:
            state = "tercapai" if size <= target else "TIDAK tercapai"
            print(f"target        {human(target)} -> {state}")
            if len(timings) > 1:
                print("percobaan: " + ", ".join(
                    f"{t_['max_px']}px/q{t_['quality']}={human(t_['size'])}" for t_ in timings))
        worst = sorted([s for s in ok_stats], key=lambda s: s.before - s.after, reverse=True)[:8]
        if worst:
            print("\ngambar terbesar yang diubah:")
            print(f"{'xref':>6} {'hal':>4} {'dari':>13} {'jadi':>11} {'dpi':>5} {'hemat':>9}")
            for s in worst:
                print(f"{s.xref:>6} {s.page:>4} {s.width}x{s.height:<7} "
                      f"{s.new_width}x{s.new_height:<6} {s.dpi:>5.0f} {human(s.before - s.after):>9}")
        if ver:
            flag = "OK" if ver.get("ok") else "MASALAH"
            print(f"\nverifikasi {flag}: {ver.get('pages_out')}/{ver.get('pages_src')} halaman, "
                  f"teks {ver.get('text_out')}/{ver.get('text_src')} char, "
                  f"render {ver.get('pages_checked')} halaman, "
                  f"beda piksel rata-rata {ver.get('mean_diff')}/255")
            for w in ver.get("warnings", []):
                print(f"  ! {w}")
        print(f"waktu: analisa {run['t_analyze']:.3f}s | encode {run['t_encode']:.3f}s | "
              f"simpan {run['t_save']:.3f}s | verifikasi {ver.get('seconds', 0):.3f}s | "
              f"total {total:.3f}s")
        if not a.raster and src_size and size > src_size * 0.9:
            print("catatan: penghematan kecil - PDF ini mungkin hanya teks/vektor. "
                  "Coba --raster (teks jadi gambar) atau turunkan --quality.")
        for f in failed:
            print(f"  gagal: xref {f.xref} hal {f.page}: {f.note}")

    if target and size > target:
        return 3
    return 0


if __name__ == "__main__":
    sys.exit(main())