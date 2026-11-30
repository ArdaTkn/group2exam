#!/usr/bin/env bash
# Optional helper: run real OpenDroneMap photogrammetry locally via Docker
# on OpenDroneMap's open-source "aukerman" agricultural dataset (77 photos),
# then ingest the resulting orthomosaic + DSM + DTM into SwardSense PoC.
set -euo pipefail

WORK_DIR="${1:-./data/odm_aukerman}"
mkdir -p "$WORK_DIR"

if [ ! -d "$WORK_DIR/images" ]; then
  echo "[1/3] Cloning OpenDroneMap/odm_data_aukerman (77 aerial RGB photos)..."
  git clone --depth 1 https://github.com/OpenDroneMap/odm_data_aukerman.git "$WORK_DIR"
fi

echo "[2/3] Running OpenDroneMap Docker (produces odm_orthophoto.tif, dsm.tif, dtm.tif)..."
docker run --rm -ti \
  -v "$(cd "$WORK_DIR" && pwd):/datasets/code" \
  opendronemap/odm \
  --project-path /datasets \
  --dsm --dtm --orthophoto-resolution 5 --dem-resolution 10 --cog

echo "[3/3] Ingesting ODM outputs into SwardSense PoC..."
docker-compose exec -T api python /app/pipeline/process_flight.py \
  --flight-id FL-AUKERMAN-ODM \
  --pasture-id PA1 \
  --date-utc 2026-07-20T09:00:00Z \
  --ortho /app/data/odm_aukerman/odm_orthophoto/odm_orthophoto.tif \
  --dsm /app/data/odm_aukerman/odm_dem/dsm.tif \
  --dtm /app/data/odm_aukerman/odm_dem/dtm.tif \
  --out-dir /app/data/drone_cogs/FL-AUKERMAN-ODM
