#!/bin/sh
# pdfcomp - pembungkus tipis; pakai venv kalau ada, kalau tidak python3 sistem.
PY=/data/home/.venv/bin/python
[ -x "$PY" ] || PY=$(command -v python3)
exec "$PY" /data/home/bin/pdfcomp.py "$@"