# SwardSense Cloud & HPC Architecture

## 1. Data Lifecycle: Farm → HPC → Cloud → Web/Mobile

SwardSense separates **compute-heavy photogrammetry/CV** from **always-on lightweight cloud services**, matching the *Cloud and HPC Resources* engineering plan:

```
[Drone Survey (DJI Mavic 3M: 20–92 GB raw)]
        │  Wired upload (avoids 10h LTE bottleneck & cloud egress fees)
        ▼
[RTU HPC "Rudens" (BeeGFS + Torque qsub + Singularity)]
   1. odm_flight.pbs      (16 cores, 160 GB RAM) -> Ortho, DSM, DTM, LAZ
   2. gdal_chm_grid.pbs   (8 cores, 48 GB RAM)   -> CHM = DSM-DTM, D2 cal, COGs, 10x10m stats
   3. yolo_dung.pbs       (L40S GPU, 8 cores)    -> dung_points.geojson
        │
        ├── Raw imagery (20–92 GB) ──▶ S3 Cold Archive (2 seasons retention)
        └── Finished COGs + STAC (~5 GB/flight) ──▶ Cloud MinIO / S3
                                                        │
        ┌───────────────────────────────────────────────┴─────────────────────┐
        ▼                                                                     ▼
[TiTiler Dynamic Tile Server]                                 [PostgreSQL 16 + PostGIS + TimescaleDB]
Streams COG tiles via HTTP Range                              Stores grid_cell, cell_day, animal_day,
(No separate raster tile cache)                               weather_hourly (hypertable), blood_sample,
        │                                                     grazing_log, decision, ingestion_audit
        └───────────────────────────────┬─────────────────────────────────────┘
                                        ▼
                        [FastAPI + Risk/Decision Engine]
                   Daily 06:00 Riga run + event-driven (<15 min on blood upload)
                                        │
                                        ▼
                        [MapLibre GL JS Web App & Alerts]
```

## 2. Why This Storage Split?
1. **Why COG + STAC + TiTiler instead of storing pixels in PostgreSQL or pre-rendering tiles?**
   - Raw/processed drone rasters are gigabytes per flight. Storing them as **Cloud-Optimized GeoTIFFs (COGs)** with internal `256×256` tiling and overview pyramids in S3/MinIO lets **TiTiler** fetch only the exact byte ranges needed for the user's current map viewport.
   - **STAC (`stac/catalog.json` + `stac/items/*.json`)** records spatial bounds, timestamps, bands, and CHM calibration coefficients (`a`, `b`, `R²`, `RMSE`) in a standard geospatial catalog.
2. **Why PostgreSQL + PostGIS + TimescaleDB for tabular & grid data?**
   - All non-image data for an entire 244-day season across 3 pastures takes `< 2 GB`.
   - **PostGIS** handles spatial joins (`paddock`, `zone_feature`, `grid_cell` `10×10 m` polygons, `dung_point`, `grass_measurement`).
   - **TimescaleDB** hypertables (`weather_hourly`) partition high-frequency time-series cleanly.
   - **PostgreSQL** enforces referential integrity (`eid` ISO 11784), `TSTZRANGE` grazing intervals, audit logs (`ingestion_audit`), and decision reproducibility (`model_versions`, `system_settings`).

## 3. Scaling From 8 ha PoC to 50 ha / 3 Pastures
| Dimension | PoC (This Repo) | Production Target (1 → 3 Pastures) |
|---|---|---|
| Area & Grid | 8 ha (`400 × 200 m`, 800 cells of `10×10 m`) | 50 ha (5,000 cells) → 150 ha (15,000 cells) |
| Flock Size | 30 sheep (`G1`) | 100 sheep → 300 sheep |
| Photogrammetry | OpenAerialMap COG crop / local Docker ODM (`scripts/run_odm_local.sh`) | RTU HPC "Rudens" Torque/Singularity (`hpc/submit_chain.sh`: 16–24 cores, 160–240 GB RAM) |
| Dung Detection | Sample `dung_points.geojson` | `hpc/yolo_dung.pbs` on L40S 48 GB GPU |
| Risk Model | Stage A rules (`w0..w_r`, Spec 4.1–4.2) + Spec 4.3 OLS test | Stage A in Season 1 → Stage B LightGBM + SHAP + MLflow after vet-labeled season |
| Deployment | Single `docker-compose.yml` (~4 GB RAM) | Docker Compose (1 pasture, ~12 vCPU / 44 GB RAM) → `k3s` + Prefect/Airflow + Prometheus/Grafana (3 pastures) |
