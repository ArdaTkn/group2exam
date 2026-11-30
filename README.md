# SwardSense PoC — Cloud & GIS Parasite-Risk Decision System

A small-scale, reproducible **Docker Compose** proof-of-concept implementing the architecture and decision logic of the **SwardSense** specification (`Description.docx`), **Cloud & HPC Resources** plan, and reference simulator (`simulator_en.html`).

## What This PoC Demonstrates
- **Real Cloud Geospatial Stack:** PostgreSQL 16 + **PostGIS** + **TimescaleDB**, **MinIO (S3)** with **STAC 1.0.0** catalog, **TiTiler** dynamic COG tile server, and **FastAPI** + **MapLibre GL JS**.
- **Open-Source Drone Imagery (`D1`):** `pipeline/fetch_open_drone.py` streams an 8 ha (`400 × 200 m`) crop from an open-licensed UAV orthomosaic on **OpenAerialMap** via HTTP range-read (with an offline Riga EPSG:3059 fallback) and derives paired `DSM`, `DTM`, `CHM`, and `NDVI` Cloud-Optimized GeoTIFFs (COGs).
- **Photogrammetry-to-Grid Pipeline (`pipeline/process_flight.py`):** Computes `CHM = DSM - DTM`, calibrates linearly against ground `D2` measurements (reporting $R^2$ and held-out RMSE $\le 2\text{ cm}$), generates COGs with overview pyramids, aggregates into **800 cells (`10 × 10 m`)**, and indexes into STAC + PostGIS.
- **Specification-Faithful Models & Decisions:**
  - **Stage A Cell Risk (Spec 4.1):** Logistic model combining $F_h$ (short grass), $F_w$ (7–28d GDD & wet days), $F_k$ (60d sheep-days × FEC + dung density), $F_m$ (moisture/wet area), $F_z$ (water/shade congregation), and $F_r$ (rest days), plus a **7-day forecast**.
  - **Stage A Sheep Scoring (Spec 4.2):** Points scale across `PCV`, `Hb`, `TP`, `Alb`, `Eos`, `FEC`, `FAMACHA`, PCV drop, group z-score, and exposure `[S−42; S−14]`.
  - **Decisions (Spec 5.1–5.3):** `MOVE_GROUP` (with `exclude_zones_geojson` uploaded to S3), `REMOVE_FROM_FLOCK` (with 24h/48h/72h vet urgency & Push/SMS preview), and `INSPECT_SHEEP`.
  - **Grass-Height Hypothesis Test (Spec 4.3):** Live OLS regression estimating $\beta_h$ and 95% CI from paired blood samples.
  - **Strict Validation (Spec 6.1):** Rejects out-of-range rows cleanly into `ingestion_audit` without silent drops.

---

## Quickstart (One-Command Startup)

```bash
git clone https://github.com/ArdaTkn/group2exam.git
cd group2exam
docker compose up -d --build
```
*(If your machine uses standalone Compose v1, run `docker-compose up -d --build`.)*

On first launch, the `seeder` container automatically fetches the open-source 8 ha UAV orthomosaic crop from OpenAerialMap, builds Cloud-Optimized GeoTIFFs + STAC metadata, populates PostGIS/TimescaleDB, and computes the 60-day risk & decision dataset (`--if-empty`).

To manually reset the demo database to a clean initial state at any time:
```bash
docker compose exec -T api python /app/pipeline/seed_demo.py
```

Open **http://localhost:8000** in your browser.
- MinIO Console: **http://localhost:9001** (`minioadmin` / `minioadmin`)
- TiTiler OpenAPI: **http://localhost:8080/docs**
- FastAPI OpenAPI: **http://localhost:8000/docs**

*(Optional)* To run real **OpenDroneMap** photogrammetry locally on `OpenDroneMap/odm_data_aukerman` (77 aerial photos) and ingest it:
```bash
bash scripts/run_odm_local.sh
```

---

## Live Interface Screenshots

### 1. Geospatial Risk & Drone COG Map + Spec 5.1–5.3 Decisions
![Dashboard Map and Decisions](docs/screenshots/01-dashboard-map-decisions.png)

### 2. Flock Register & Individual Sheep Card (Spec 4.2)
![Flock and Sheep Card](docs/screenshots/02-flock-sheep-card.png)

### 3. MinIO S3 COG/STAC Objects & PostGIS/TimescaleDB Live Row Counts
![Cloud and HPC Architecture](docs/screenshots/03-cloud-hpc-architecture.png)

---

## Key REST API Endpoints (Spec 6.3)
| Endpoint | Purpose |
|---|---|
| `GET /health` | Live check of PostGIS, TimescaleDB, MinIO S3, and TiTiler |
| `GET /api/overview?date=YYYY-MM-DD` | KPIs, active paddock, flights, CHM RMSE |
| `GET /api/map/cells?date=YYYY-MM-DD` | 800 `10×10 m` GeoJSON cells with `risk_score`, `risk_7d_score`, and $F_h..F_r$ |
| `GET /paddocks/{id}/risk?date=` | Paddock p80 risk, high-risk share, median grass height, rest days |
| `GET /animals/{eid}/status` | Full blood & exposure history for one sheep |
| `GET /decisions?status=open` | Open/confirmed/rejected decisions + Spec 5.3 JSON |
| `PATCH /decisions/{id}` | Confirm, reject with reason, or set `vet_outcome` label |
| `POST /blood-samples` | Upload & validate D4/D7 CSV, score sheep, trigger Decision 2 |
| `POST /grass-measurements` | Record field sward-stick / rising-plate measurement |
| `POST /grazing-log` | Upload & validate D6 grazing movements |
| `GET /api/hypothesis` | Spec 4.3 OLS regression ($\beta_h$, 95% CI, p-value, verdict) |
| `PUT /api/settings` | Update model weights/thresholds in DB & recompute all risks |

---

## 5-Minute Live Class Demo Script
1. **Architecture & Health (30s):** Point to the top bar badges (`PostGIS: OK`, `TimescaleDB: OK`, `MinIO S3: OK`, `TiTiler COG: OK`) and open **Tab 5 (Cloud & HPC Architecture)** to explain how raw drone imagery stays off the Cloud VM while only COGs (~5 GB/flight in production) and `10×10 m` PostGIS rows live in the cloud.
2. **Drone COG + Risk Map (1 min):** Toggle **RGB Orthomosaic (COG)** and **Grass Height CHM (COG)** (served directly from MinIO via TiTiler HTTP range requests), switch between the two flights (`2026-06-20` vs `2026-07-14`), and click a `10×10 m` cell in `P03` near the water point to inspect $F_h..F_r$ and the 7-day forecast.
3. **Decisions & Sheep Card (1 min):** Open **Tab 1 (Decisions)** to show `MOVE_GROUP` (`P03 → P04/P01`) and `REMOVE_FROM_FLOCK` with Spec 5.3 JSON payloads. Open **Tab 2 (Flock & Sheep Card)** and click an `action`/`critical` sheep to show its PCV curve and top 3 SHAP-style reasons.
4. **Live Ingestion & Validation Audit (1.5 min):** Open **Tab 3 (Live Ingest & Validation)** and click **Upload Round 3 Demo CSV**. Show that 30 valid rows are accepted and **1 invalid row (`pcv_pct = 99.0`) is caught and logged in `ingestion_audit`** instead of being silently dropped—while new `REMOVE_FROM_FLOCK` alerts appear immediately.
5. **Hypothesis Test & Configurability (1 min):** Open **Tab 4** to show $\beta_h$ and its 95% CI, adjust `w_h` or `H_ref`, click **Save & Recompute**, and highlight `hpc/submit_chain.sh` as the exact path to scale from this 8 ha PoC to 50 ha / 3 pastures on RTU HPC "Rudens".
