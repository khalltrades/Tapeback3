#!/bin/sh
# Container entrypoint: create demo data on first boot if no real data is present.
set -e
DATA_DIR="${DATA_DIR:-/data/market}"
mkdir -p "$DATA_DIR"
if [ ! -f "$DATA_DIR/NQ.parquet" ] && [ "${DEMO_DATA_ON_BOOT:-1}" = "1" ]; then
  echo "No market data found - generating SYNTHETIC demo data in $DATA_DIR"
  python scripts/make_demo_data.py --years "${DEMO_YEARS:-5}" --out "$DATA_DIR"
fi
exec uvicorn app.main:app --host 0.0.0.0 --port "${PORT:-8000}" --workers "${WEB_CONCURRENCY:-1}" --proxy-headers --forwarded-allow-ips="*"
