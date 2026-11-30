---
title: "SwardSense Proof-of-Concept: Cloud, GIS & Parasite-Risk Decision System"
subtitle: "Implementation Summary, Data Architecture & Live Demonstration Guide"
author: "Group 2"
date: "November 2026"
---

## 1. Executive Summary

We designed and implemented a reproducible, containerized **Proof-of-Concept (PoC)** for the **SwardSense** automated pasture monitoring and sheep parasite-risk decision support system, following the technical specification (*Description.docx*), the *Cloud and HPC Resources* engineering plan, and the reference simulation model (*simulator_en.html*).

- **GitHub Repository:** `https://github.com/ArdaTkn/group2exam`
- **One-Command Startup:** `git clone https://github.com/ArdaTkn/group2exam.git && cd group2exam && docker compose up -d --build`
- **Web Dashboard:** `http://localhost:8000` (FastAPI + MapLibre GL JS + TiTiler)
- **Scale Demonstrated:** 8 ha (`400 × 200 m`, **800 grid cells** of `10 × 10 m`) across 4 grazing paddocks (`P01–P04`), 1 hospital paddock (`P05`), **30 sheep** (`G1`), **2 UAV flights**, and **60 daily time steps** (`48,000 cell_day` rows and `1,800 animal_day` rows).

On first launch, a dedicated `seeder` container automatically streams an open-source UAV orthomosaic crop, runs the photogrammetry-to-grid calibration pipeline, uploads Cloud-Optimized GeoTIFFs (COGs) and STAC metadata to MinIO S3, populates PostgreSQL/PostGIS/TimescaleDB, and computes Stage A cell risks, sheep health categories, and operational decisions.

---

## 2. Cloud & HPC Data Architecture

A core engineering principle from the *Cloud and HPC Resources* specification is separating **compute-intensive photogrammetry/computer vision** from **always-on lightweight cloud services**:

1. **Farm → HPC (Avoids LTE & Egress Bottlenecks):** Raw drone imagery (20–92 GB per 50 ha flight) is never pushed over farm LTE or routed through cloud VMs before processing. In production, raw imagery is uploaded over a wired network to the RTU HPC cluster (*"Rudens"*, BeeGFS + Torque/Moab `qsub` + Singularity), where chained jobs run `OpenDroneMap → GDAL CHM & 10m grid → PyTorch/YOLO dung inference`. Raw images then move to cold archive (2-season retention), while only finished products (~5 GB/flight) sync to Cloud S3.
2. **Object Storage & Streaming Maps (`MinIO S3` + `STAC 1.0.0` + `TiTiler`):**
   - Processed rasters (`ortho_rgb.tif`, `dsm.tif`, `dtm.tif`, `chm_cm.tif`, `ndvi.tif`) are stored as **Cloud-Optimized GeoTIFFs (COGs)** with internal tiling and overview pyramids, indexed in a **STAC 1.0.0** catalog (`stac/catalog.json` and per-flight `stac/items/*.json`).
   - **TiTiler** streams map tiles dynamically via HTTP Range requests directly from MinIO S3—eliminating the need for a separate pre-rendered raster tile cache.
3. **Structured & Geospatial Database (`PostgreSQL 16` + `PostGIS` + `TimescaleDB`):**
   - All non-image datasets (`D2–D7`) for a full season are compact and stored in PostgreSQL/PostGIS (`paddock`, `zone_feature`, `grid_cell`, `flight`, `grass_measurement`, `animal`, `grazing_log` with `TSTZRANGE`, `blood_sample`, `dung_point`, `cell_day`, `animal_day`, `decision`, `system_settings`, `ingestion_audit`).
   - High-frequency hourly weather (`weather_hourly`) is stored in a **TimescaleDB hypertable**.

---

## 3. Open-Source Drone Imagery & Processing Pipeline

To demonstrate real geospatial processing without waiting for proprietary farm flights, `pipeline/fetch_open_drone.py` queries the **OpenAerialMap** metadata API and streams an 8 ha (`400 × 200 m`) crop from a CC-BY UAV survey (*Suryabinayak ward 10*, `EPSG:32645`, resampled to `25 cm/px`) via `rasterio` HTTP range-reads (with a deterministic `EPSG:3059` Riga reference fallback when offline).

From this real UAV imagery, `pipeline/process_flight.py` executes the full specification workflow for two seasonal flights (`FL-2026-06-20-PA1` and `FL-2026-07-14-PA1`):

- **CHM Computation & Ground Calibration:** Computes `CHM_raw = (DSM − DTM) × 100` (cm) and performs linear regression calibration (`h_true = a × h_CHM + b`) against 40 `D2` W-transect ground measurements (70/30 train/held-out split):
  - `FL-2026-06-20-PA1`: $R^2 = 0.870$, held-out **RMSE = 0.81 cm**
  - `FL-2026-07-14-PA1`: $R^2 = 0.919$, held-out **RMSE = 0.76 cm** *(well below the Spec 7.1 target of $\le 2.0\text{ cm}$)*
- **COG Conversion & Grid Aggregation:** Translates all rasters to validated COGs via `rio-cogeo`, aggregates pixels into **800 cells of `10 × 10 m`** (`h_med_cm`, `h_p10_cm`, `share_below5cm`, `ndvi`, `dung_per_100m2`), uploads to MinIO + STAC, and writes to PostGIS.

---

## 4. Risk Models, Decision Logic & Strict Validation

All core algorithms from `Description.docx` and `simulator_en.html` are implemented in `api/risk_engine.py` and `api/validation.py` with configurable weights stored in PostgreSQL (`system_settings`):

| Module | Specification Section | Implemented Behavior |
|---|---|---|
| **Cell Risk Model (Stage A)** | Spec 4.1 | Daily logistic risk $R_{c,t} = \sigma(w_0 + w_h F_h + w_w F_w + w_k F_k + w_m F_m + w_z F_z - w_r F_r)$ across 6 normalized factors (`[t−28; t−7]` GDD/wet days, `[t−60; t−7]` sheep-days × FEC + dung density, moisture, water/shade zones, rest days) plus a **7-day forecast** (`risk_7d_score`). |
| **Sheep Scoring (Stage A)** | Spec 4.2 | Configurable points scale across `PCV`, `Hb`, `TP`, `Alb`, `Eos`, `FEC`, `FAMACHA`, PCV drop $\ge 5$ pts, group z-score $<-2$, and `[S−42; S−14]` exposure (`normal`, `watch`, `action`, `critical`) + optional `TST` anaemia-only mode, returning top 3 explanatory factors. |
| **Decision Engine** | Spec 5.1–5.3 | Generates `MOVE_GROUP` (with `exclude_zones_geojson` uploaded to S3), `REMOVE_FROM_FLOCK` (24h/48h/72h vet urgency + Push/SMS alert text), and `INSPECT_SHEEP`. Decisions support confirmation, rejection with reason, and veterinarian outcome labeling (`PATCH /decisions/{id}`). |
| **Hypothesis Test** | Spec 4.3 | Live OLS regression (`GET /api/hypothesis`) testing $\Delta\text{PCV}$ against `ShortGrassDays`, `GDD`, and exposure across paired non-treated blood samples, reporting $\beta_h$, 95% CI, and p-value. |
| **Validation & Audit** | Spec 6.1 | Strict schema, `eid` foreign-key, timestamp (`sampled_utc <= reported_utc`), and physiological range checks (`PCV 5–60%`, `height 0–100 cm`). Invalid rows are **never silently dropped**; every upload writes an audit trail to `ingestion_audit`. |

---

## 5. Visual Walkthrough (Live Application Screenshots)

### 5.1 Geospatial Risk & Drone COG Map + Decisions (Spec 5.1–5.3)
Real OpenAerialMap RGB orthomosaic streamed from MinIO via TiTiler underneath the `10 × 10 m` risk grid, paddock boundaries (`P01–P04`), water/wet zones, and dung detections, paired with open decision cards and Spec 5.3 JSON payloads.

![Geospatial Risk Map and Decisions](docs/screenshots/01-dashboard-map-decisions.png)

### 5.2 Canopy Height Model (CHM) Layer & Individual Sheep Card (Spec 4.2)
Toggling the `Grass Height CHM (COG)` layer clearly contrasts heavily grazed short grass in `P03` against taller sward in `P01/P02/P04`, while the Flock & Sheep Card panel displays the 30-sheep register, PCV trajectory chart, and top 3 scoring factors.

![CHM Layer and Sheep Card](docs/screenshots/02-flock-sheep-card.png)

### 5.3 Interactive Data Entry & Validation Audit (Spec 6.1)
Users can interactively add **Blood Samples (D4/D7)**, **Between-Flight Grass Height Measurements (D2)**, **Daily Weather (D3, TimescaleDB)**, and **Grazing Moves (D6)**, or upload CSV batches—each validated against specification bounds and immediately recomputing risks, decisions, map layers, and all 6 analytics charts.

![Interactive Data Entry and Validation](docs/screenshots/03-cloud-hpc-architecture.png)

### 5.4 Live 6-Chart Season Analytics & Linear Regression (Spec 4.3)
All 6 Chart.js visualizations update dynamically after any data entry or threshold change: (1) Flock Mean & 10th-Percentile PCV vs. Action/Critical thresholds, (2) Mean FEC & Flagged Sheep counts, (3) Daily Temp, Soil Moisture & Precipitation, (4) Pasture Risk (`p80` & `+7d Forecast`) vs. Mean Grass Height, (5) Paddock Comparison (`P01–P04`), and (6) Spec 4.3 OLS Linear Regression scatter plot (`ShortGrassDays` vs. `ΔPCV`) with live regression fit line.

![Live 6-Chart Season Analytics and Linear Regression](docs/screenshots/04-live-analytics-6-charts.png)

### 5.5 Data Sources & Provenance (Where Every Dataset Comes From)
- **Drone RGB Orthomosaic (`D1`):** Real open-licensed (CC-BY) UAV survey streamed dynamically via HTTP range-reads from the **OpenAerialMap API** (*Suryabinayak ward 10*, `EPSG:32645`, 8 ha `400 × 200 m` crop resampled to `25 cm/px`), with a deterministic offline `EPSG:3059` Riga reference generator as fallback.
- **Photogrammetry Surfaces (`DSM`, `DTM`, `CHM`, `NDVI`):** Derived from the real UAV RGB imagery + Excess Green vegetation index (`ExG`) and rolling micro-topography for two seasonal flights (`2026-06-20` and `2026-07-14`), then converted to validated COGs and calibrated against `D2`.
- **Tabular & Boundary Datasets (`D2–D7`):** Generated in `pipeline/seed_demo.py` using the exact biological/weather equations and CSV/GeoJSON schemas defined in `Description.docx` and `simulator_en.html` (40 W-transect grass measurements per flight, 60 days × 24h weather, 4 paddocks + hospital paddock + water/wet/shade zones, 30 sheep `ISO 11784`, grazing log, and 3 rounds of blood/FEC/FAMACHA samples).

---

## 6. Scaling Path: From 8 ha PoC to 50 ha / 3 Pastures

| Dimension | This PoC (`docker-compose.yml`) | Production Target (1 → 3 Pastures) |
|---|---|---|
| **Spatial Footprint** | 8 ha (`400 × 200 m`, 800 cells of `10 × 10 m`) | 50 ha (5,000 cells) → 150 ha (15,000 cells) |
| **Flock Size** | 30 sheep (`G1`) | 100 sheep → 300 sheep |
| **Photogrammetry & CV** | OpenAerialMap COG crop / optional local Docker ODM (`scripts/run_odm_local.sh`) | RTU HPC *"Rudens"* Torque/Singularity (`hpc/submit_chain.sh`: 16–24 cores, 160–240 GB RAM; L40S GPU for YOLO dung detection) |
| **Risk & Health Models** | Stage A configurable logistic & points rules + OLS hypothesis test | Stage A (Season 1) → Stage B LightGBM + SHAP + MLflow after veterinarian outcome labeling |
| **Cloud Deployment** | Single cross-platform `docker-compose.yml` (`auto-seeder` included) | Docker Compose (1 pasture, ~12 vCPU / 44 GB RAM) → `k3s` + Prefect/Airflow + Prometheus/Grafana (3 pastures) |

---

## 7. Verification Summary & 5-Minute Live Demo Flow

All services and interactive workflows were verified end-to-end against the live Docker stack:

- **Service Health (`GET /health`):** `postgis: true`, `timescaledb: true`, `minio: true`, `titiler: true`.
- **Dynamic Tile Streaming:** TiTiler `/cog/info` and `/cog/tiles/WebMercatorQuad/{z}/{x}/{y}.png` returned HTTP 200 PNG tiles for both `ortho_rgb.tif` (`36,698` bytes at z16) and `chm_cm.tif` (`23,822` bytes at z16).
- **Live Ingestion & Validation Demo (`POST /api/demo/upload-round3`):** Ingested `blood_samples_round3_demo.csv` (31 rows) → **30 accepted**, **1 rejected** (`pcv_pct = 99.0` out of `[5.0, 60.0]`, logged in `ingestion_audit`), triggering **20** evaluated decisions.
- **Browser UI Check:** Verified via headless Chrome + WebGL across all 6 map layer toggles, flight switching, `Run 06:00 Pipeline`, and all 5 tabs with zero JavaScript runtime errors.

### Recommended 5-Minute Class Demo Sequence
1. **Health & Cloud Architecture (Tab 5, 30s):** Show all 4 green service badges and explain why heavy drone COGs stay in S3/MinIO (streamed via TiTiler) while tabular/grid metrics live in PostGIS/TimescaleDB.
2. **Interactive Drone & Risk Map (1 min):** Toggle `RGB Orthomosaic (COG)`, `Grass Height CHM (COG)`, `10×10 m Risk Grid`, and `7-Day Risk Forecast`; click a `10×10 m` cell in `P03` to inspect all 6 risk factors ($F_h..F_r$).
3. **Decisions & Sheep Card (Tabs 1–2, 1 min):** Inspect a `REMOVE_FROM_FLOCK` / `MOVE_GROUP` decision JSON payload and open Sheep `0101` to view its PCV trend chart.
4. **Live CSV Ingestion & Audit (Tab 3, 1.5 min):** Click **Upload Round 3 Demo CSV** to demonstrate real-time rejection of the invalid `pcv_pct=99.0` row in `Ingestion Audit Log` alongside immediate new alerts.
5. **Hypothesis Test & HPC Scaling (Tab 4 & `hpc/`, 1 min):** Show $\beta_h$, edit `w_h` or `H_ref` to recompute risks live, and reference `hpc/submit_chain.sh` for RTU HPC scaling.
