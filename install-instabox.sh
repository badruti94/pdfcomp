#!/usr/bin/env bash
# Pasang pdfcomp ke sandbox instabox.
#   ./install-instabox.sh            # sandbox "dev"
#   ./install-instabox.sh nama-box
# Aman dijalankan berulang: venv dipakai ulang, hanya paket yang kurang dipasang.
set -euo pipefail

SB="${1:-dev}"
HERE="$(cd "$(dirname "$0")" && pwd)"

echo "== 1/4 siapkan direktori di $SB =="
instabox exec "$SB" -- 'mkdir -p /data/home/bin /data/home/work'

echo "== 2/4 unggah skrip =="
instabox push "$SB" "$HERE/pdfcomp.py" /data/home/bin/pdfcomp.py
instabox push "$SB" "$HERE/pdfcomp-wrapper.sh" /data/home/bin/pdfcomp

echo "== 3/4 venv + pymupdf + pillow =="
instabox exec "$SB" -- 'set -e
  [ -x /data/home/.venv/bin/python ] || python3 -m venv /data/home/.venv
  /data/home/.venv/bin/pip -q install --upgrade pip >/dev/null 2>&1 || true
  /data/home/.venv/bin/pip -q install pymupdf pillow
  chmod +x /data/home/bin/pdfcomp
  /data/home/.venv/bin/python -c "import pymupdf, PIL; print(\"pymupdf\", pymupdf.__doc__.splitlines()[0] if pymupdf.__doc__ else \"\", \"| pillow\", PIL.__version__)"'

echo "== 4/4 cek =="
instabox exec "$SB" -- 'pdfcomp --help >/dev/null && echo "ok: pdfcomp siap dipakai (contoh: pdfcomp file.pdf --preset tiny -o kecil.pdf)"'

echo
echo "Contoh pemakaian di dalam sandbox:"
echo "  instabox ssh $SB"
echo "  cd /data/home/work && pdfcomp 668617.pdf --target-mb 1.5 -o 668617.kecil.pdf"