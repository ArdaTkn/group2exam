"""
End-to-end deterministic PoC seeder for SwardSense:
  - Fetches/builds 2 open-source 8 ha (400x200m) UAV flights (2026-06-20 and 2026-07-14)
  - Generates D5 (4 paddocks + hospital paddock + water/shade/wet_area zones) aligned to the drone footprint
  - Generates D2 (grass height ground points), D3 (60 days hourly weather), D6 (30 sheep + grazing log)
  - Generates D4/D7 (blood samples rounds 1 & 2 loaded now, plus round 3 demo CSV with 1 invalid row for live upload)
  - Processes flights into COGs + STAC -> MinIO and 800 x 10m cells -> PostGIS
  - Runs Stage A risk engine, sheep scoring, decision generation, and hypothesis test
"""
import csv
import json
import math
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
import numpy as np
from pyproj import Transformer
import rasterio

from api.db import get_conn
from api.risk_engine import compute_cell_and_animal_days, generate_decisions, score_blood_samples
from api.storage import ensure_buckets, upload_json
from api.validation import validate_blood_rows, validate_grass_rows, validate_grazing_rows
from pipeline.fetch_open_drone import prepare_two_demo_flights
from pipeline.process_flight import process_flight


DATA_DIR = Path("/app/data")
START_DATE = date(2026, 5, 20)  # 60-day window ending 2026-07-18
N_DAYS = 60


def _build_d5_geojson(crs_str: str, x0: float, y_top: float, w_m: float, h_m: float) -> tuple[dict, dict, list[dict]]:
    tf = Transformer.from_crs(crs_str, "EPSG:4326", always_xy=True)

    def rect_wgs84(xmin, ymin, xmax, ymax):
        pts = [
            tf.transform(xmin, ymin),
            tf.transform(xmax, ymin),
            tf.transform(xmax, ymax),
            tf.transform(xmin, ymax),
            tf.transform(xmin, ymin),
        ]
        return [[round(p[0], 7), round(p[1], 7)] for p in pts]

    y_bot = y_top - h_m
    y_mid = y_top - h_m / 2.0
    x_mid = x0 + w_m / 2.0

    paddocks = [
        ("P01", "paddock", 2.0, rect_wgs84(x0, y_mid, x_mid, y_top)),
        ("P02", "paddock", 2.0, rect_wgs84(x_mid, y_mid, x0 + w_m, y_top)),
        ("P03", "paddock", 2.0, rect_wgs84(x0, y_bot, x_mid, y_mid)),
        ("P04", "paddock", 2.0, rect_wgs84(x_mid, y_bot, x0 + w_m, y_mid)),
        # Hospital paddock just south of P04 (not in main 8ha grid, used as isolation destination)
        ("P05", "hospital", 0.5, rect_wgs84(x_mid, y_bot - 50, x_mid + 100, y_bot)),
    ]

    zones = [
        ("ZN-WATER-P01", "P01", "water", rect_wgs84(x0 + 85, y_top - 65, x0 + 115, y_top - 35)),
        ("ZN-WATER-P02", "P02", "water", rect_wgs84(x_mid + 85, y_top - 65, x_mid + 115, y_top - 35)),
        ("ZN-WATER-P03", "P03", "water", rect_wgs84(x0 + 85, y_top - 140, x0 + 115, y_top - 110)),
        ("ZN-WATER-P04", "P04", "water", rect_wgs84(x_mid + 85, y_top - 140, x_mid + 115, y_top - 110)),
        ("ZN-SHADE-W", "P01", "shade", rect_wgs84(x0, y_bot, x0 + 20, y_top)),
        ("ZN-WET-HOLLOW", "P03", "wet_area", rect_wgs84(x0 + 30, y_bot + 15, x0 + 170, y_bot + 45)),
        ("ZN-WET-EAST", "P04", "wet_area", rect_wgs84(x_mid + 30, y_bot + 30, x_mid + 150, y_bot + 60)),
    ]

    features = []
    for pid, zt, area, coords in paddocks:
        features.append({
            "type": "Feature",
            "properties": {"pasture_id": "PA1", "paddock_id": pid, "zone_type": zt, "area_ha": area, "valid_from": "2026-04-01"},
            "geometry": {"type": "Polygon", "coordinates": [coords]},
        })
    for zid, pid, zt, coords in zones:
        features.append({
            "type": "Feature",
            "properties": {"pasture_id": "PA1", "zone_id": zid, "paddock_id": pid, "zone_type": zt},
            "geometry": {"type": "Polygon", "coordinates": [coords]},
        })
    return {"type": "FeatureCollection", "features": features}, paddocks, zones


def _seed_d2_grass_measurements(crs_str: str, x0: float, y_top: float, dsm_path: Path, dtm_path: Path, flight_date: str, seed: int) -> list[dict]:
    rng = np.random.default_rng(seed)
    tf = Transformer.from_crs(crs_str, "EPSG:4326", always_xy=True)
    points = []
    with rasterio.open(dsm_path) as ds, rasterio.open(dtm_path) as dt:
        dsm = ds.read(1)
        dtm = dt.read(1)
        chm_raw = (dsm - dtm) * 100.0
        for idx in range(40):
            # W-transect spread across 400x200m
            xm = 20.0 + (idx / 39.0) * 360.0
            ym = 25.0 + (idx % 5) * 38.0 + rng.uniform(-6, 6)
            mx = x0 + xm
            my = y_top - ym
            r_idx, c_idx = rasterio.transform.rowcol(ds.transform, mx, my)
            r_idx = max(0, min(ds.height - 1, r_idx))
            c_idx = max(0, min(ds.width - 1, c_idx))
            raw_val = float(chm_raw[r_idx, c_idx])
            true_cm = round(max(1.0, 1.08 * raw_val + 0.6 + float(rng.normal(0, 0.75))), 1)
            pad = ("P01" if xm < 200 else "P02") if ym < 100 else ("P03" if xm < 200 else "P04")
            lon, lat = tf.transform(mx, my)
            points.append({
                "measure_id": f"GH-{flight_date}-{idx+1:03d}",
                "date_utc": f"{flight_date}T08:{idx % 60:02d}:00Z",
                "pasture_id": "PA1",
                "paddock_id": pad,
                "lat": round(lat, 7),
                "lon": round(lon, 7),
                "height_cm": true_cm,
                "method": "sward_stick",
                "operator": "op01",
                "note": "w_transect_cal",
            })
    return points


def _seed_dung_geojson(crs_str: str, x0: float, y_top: float, flight_id: str, heavy_p3: bool, seed: int) -> Path:
    rng = np.random.default_rng(seed)
    tf = Transformer.from_crs(crs_str, "EPSG:4326", always_xy=True)
    feats = []
    n_pts = 95 if heavy_p3 else 55
    for k in range(n_pts):
        if k < int(n_pts * 0.55) and heavy_p3:
            # Clustered in P03 around water/wet area
            xm = float(rng.normal(100, 35))
            ym = float(rng.normal(145, 25))
        else:
            xm = float(rng.uniform(15, 385))
            ym = float(rng.uniform(15, 185))
        xm = max(5.0, min(395.0, xm))
        ym = max(5.0, min(195.0, ym))
        lon, lat = tf.transform(x0 + xm, y_top - ym)
        feats.append({
            "type": "Feature",
            "properties": {"flight_id": flight_id, "confidence": round(float(rng.uniform(0.76, 0.98)), 2)},
            "geometry": {"type": "Point", "coordinates": [round(lon, 7), round(lat, 7)]},
        })
    out = DATA_DIR / f"dung_{flight_id}.geojson"
    out.write_text(json.dumps({"type": "FeatureCollection", "features": feats}, indent=2), encoding="utf-8")
    return out


def _seed_weather_hourly() -> list[tuple]:
    rng = np.random.default_rng(77)
    rows = []
    sm = 29.0
    anom = 0.0
    for d in range(N_DAYS):
        cur_d = START_DATE + timedelta(days=d)
        base_t = 14.5 + 4.0 * math.sin(2 * math.pi * d / 120.0)
        anom = 0.65 * anom + float(rng.normal(0, 1.4))
        t_day = base_t + anom
        rain_day = float(-5.2 * math.log(max(rng.random(), 1e-6))) if rng.random() < 0.45 else 0.0
        sm = max(14.0, min(42.0, sm + rain_day * 1.15 - 0.14 * max(t_day, 0)))
        for h in range(24):
            ts = datetime(cur_d.year, cur_d.month, cur_d.day, h, 0, tzinfo=timezone.utc)
            t_hr = round(t_day - 3.5 * math.cos(2 * math.pi * (h - 3) / 24.0), 1)
            rh = round(max(45.0, min(98.0, 74.0 + (14.0 if rain_day > 0 else 0.0) + 12.0 * math.cos(2 * math.pi * (h - 3) / 24.0))), 1)
            precip = round(rain_day / 4.0, 2) if (rain_day > 0 and 4 <= h < 8) else 0.0
            rows.append(("WS-PA1", ts, t_hr, rh, precip, round(float(rng.uniform(1.0, 4.5)), 1), max(0.0, round(450 * math.sin(math.pi * max(0, h - 5) / 14.0), 1)), 45.0 if rain_day > 0 else 10.0, round(sm, 1), round(t_day - 1.2, 1)))
    return rows


def run_seed():
    ensure_buckets()
    raw_dir = DATA_DIR / "drone_raw"
    cog_dir = DATA_DIR / "drone_cogs"
    demo_dir = DATA_DIR / "demo_uploads"
    demo_dir.mkdir(parents=True, exist_ok=True)

    # 1. Fetch/build open-source UAV flights
    manifest = prepare_two_demo_flights(raw_dir)
    prov = manifest["provenance"]
    crs_str = prov["crs"]
    x0 = prov["origin_x"]
    y_top = prov["origin_y_top"]

    # 2. D5 Boundaries
    d5_gj, paddocks, zones = _build_d5_geojson(crs_str, x0, y_top, 400.0, 200.0)
    (DATA_DIR / "d5_boundaries.geojson").write_text(json.dumps(d5_gj, indent=2), encoding="utf-8")
    upload_json(d5_gj, "PA1/boundaries/d5_boundaries.geojson")

    with get_conn() as conn, conn.cursor() as cur:
        # Clear dependent state for clean idempotent re-seeding
        cur.execute("TRUNCATE TABLE decision, animal_day, cell_day, blood_sample, grazing_log, animal, weather_hourly, weather_daily, grass_measurement, dung_point, flight, grid_cell, zone_feature, paddock, ingestion_audit RESTART IDENTITY CASCADE")
        for pid, zt, area, coords in paddocks:
            wkt = "POLYGON((" + ", ".join(f"{p[0]} {p[1]}" for p in coords) + "))"
            cur.execute(
                "INSERT INTO paddock (paddock_id, pasture_id, zone_type, area_ha, valid_from, geom) VALUES (%s, 'PA1', %s, %s, '2026-04-01', ST_GeomFromText(%s, 4326))",
                (pid, zt, area, wkt),
            )
        for zid, pid, zt, coords in zones:
            wkt = "POLYGON((" + ", ".join(f"{p[0]} {p[1]}" for p in coords) + "))"
            cur.execute(
                "INSERT INTO zone_feature (zone_id, pasture_id, paddock_id, zone_type, geom) VALUES (%s, 'PA1', %s, %s, ST_GeomFromText(%s, 4326))",
                (zid, pid, zt, wkt),
            )

    # 3. D2 Grass measurements + process both flights into COGs + STAC + PostGIS
    f_specs = [
        ("FL-2026-06-20-PA1", "2026-06-20T07:40:00Z", False, 111),
        ("FL-2026-07-14-PA1", "2026-07-14T07:40:00Z", True, 222),
    ]
    all_d2 = []
    for fid, dt_str, heavy_p3, sd in f_specs:
        finfo = manifest["flights"][fid]
        d2_pts = _seed_d2_grass_measurements(crs_str, x0, y_top, Path(finfo["dsm_raw"]), Path(finfo["dtm_raw"]), dt_str[:10], sd)
        all_d2.extend(d2_pts)
        dung_path = _seed_dung_geojson(crs_str, x0, y_top, fid, heavy_p3=heavy_p3, seed=sd)
        res = process_flight(
            flight_id=fid,
            pasture_id="PA1",
            date_utc=dt_str,
            ortho_raw=Path(finfo["ortho_raw"]),
            dsm_raw=Path(finfo["dsm_raw"]),
            dtm_raw=Path(finfo["dtm_raw"]),
            ndvi_raw=Path(finfo["ndvi_raw"]),
            grass_points_wgs84=d2_pts,
            dung_geojson_path=dung_path,
            out_cog_dir=cog_dir / fid,
            source_meta=prov,
        )
        print(f"[seed_demo] Processed {fid}: cells={res['cells_processed']}, RMSE={res['calibration']['rmse_cm']} cm, R2={res['calibration']['r2']}")

    accepted_d2, err_d2 = validate_grass_rows(all_d2)
    with get_conn() as conn, conn.cursor() as cur:
        cur.executemany(
            """
            INSERT INTO grass_measurement (measure_id, date_utc, pasture_id, paddock_id, lat, lon, height_cm, method, operator, note, geom)
            VALUES (%(measure_id)s, %(date_utc)s, %(pasture_id)s, %(paddock_id)s, %(lat)s, %(lon)s, %(height_cm)s, %(method)s, %(operator)s, %(note)s, ST_SetSRID(ST_MakePoint(%(lon)s, %(lat)s), 4326))
            """,
            accepted_d2,
        )
        cur.execute(
            "INSERT INTO ingestion_audit (dataset_type, filename, total_rows, accepted_rows, rejected_rows, errors_json) VALUES ('grass_measurements', 'd2_w_transects.csv', %s, %s, %s, %s::jsonb)",
            (len(all_d2), len(accepted_d2), len(err_d2), json.dumps(err_d2)),
        )

    # 4. D3 Weather (60 days x 24h)
    w_rows = _seed_weather_hourly()
    with get_conn() as conn, conn.cursor() as cur:
        cur.executemany(
            """
            INSERT INTO weather_hourly (station_id, ts_utc, t_air_c, rh_pct, precip_mm, wind_ms, solar_wm2, leaf_wet_min, soil_moist_10cm_pct, soil_t_10cm_c)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            """,
            w_rows,
        )

    # 5. D6 Sheep register (30 sheep) & Grazing Log
    rng = np.random.default_rng(7)
    animals = []
    for i in range(30):
        eid = f"428000000{400100 + i:06d}"
        vid = f"{101 + i:04d}"
        animals.append((eid, vid, "F", date(2022 + (i % 3), 3, 1 + (i % 20)), "Latvian Darkhead", "lactating" if i % 2 == 0 else "active", "G1", date(2026, 4, 20)))

    grazing_raw = [
        {"grazing_id": "GR-001", "group_id": "G1", "pasture_id": "PA1", "paddock_id": "P01", "in_utc": "2026-05-20T06:00:00Z", "out_utc": "2026-06-08T18:00:00Z", "head_count": "30", "entry_height_cm": "12.0", "exit_height_cm": "6.0"},
        {"grazing_id": "GR-002", "group_id": "G1", "pasture_id": "PA1", "paddock_id": "P02", "in_utc": "2026-06-08T18:00:00Z", "out_utc": "2026-06-28T18:00:00Z", "head_count": "30", "entry_height_cm": "10.5", "exit_height_cm": "5.2"},
        {"grazing_id": "GR-003", "group_id": "G1", "pasture_id": "PA1", "paddock_id": "P03", "in_utc": "2026-06-28T18:00:00Z", "out_utc": "2026-07-19T18:00:00Z", "head_count": "30", "entry_height_cm": "9.2", "exit_height_cm": "3.4"},
    ]
    acc_gr, err_gr = validate_grazing_rows(grazing_raw, {"P01", "P02", "P03", "P04", "P05"})

    with get_conn() as conn, conn.cursor() as cur:
        cur.executemany(
            "INSERT INTO animal (eid, visual_id, sex, birth_date, breed, status, group_id, group_from) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
            animals,
        )
        cur.executemany(
            """
            INSERT INTO grazing_log (grazing_id, group_id, pasture_id, paddock_id, period, head_count, entry_height_cm, exit_height_cm)
            VALUES (%(grazing_id)s, %(group_id)s, %(pasture_id)s, %(paddock_id)s, tstzrange(%(in_utc)s, %(out_utc)s), %(head_count)s, %(entry_height_cm)s, %(exit_height_cm)s)
            """,
            acc_gr,
        )
        cur.execute(
            "INSERT INTO ingestion_audit (dataset_type, filename, total_rows, accepted_rows, rejected_rows, errors_json) VALUES ('grazing_log', 'grazing_log.csv', %s, %s, %s, %s::jsonb)",
            (len(grazing_raw), len(acc_gr), len(err_gr), json.dumps(err_gr)),
        )

    # 6. Run cell_day & animal_day across the 60 days so exposures exist for blood rounds
    with get_conn() as conn:
        pipe_res = compute_cell_and_animal_days(conn)
        print(f"[seed_demo] Initial pipeline computed: {pipe_res}")

    # 7. Generate D4/D7 blood samples: Round 1 (2026-06-10), Round 2 (2026-07-02), Round 3 Demo CSV (2026-07-17)
    def make_blood_round(round_num: int, sample_date: str, pcv_shift: float, include_bad_row: bool = False) -> list[dict]:
        rows = []
        for idx, (eid, vid, *_rest) in enumerate(animals):
            # Make sheep indices 0..4 more susceptible so realistic action/critical cases emerge on short grass
            suscept = 4.5 if idx < 3 else (2.5 if idx < 7 else 0.0)
            pcv = round(max(11.5, min(38.0, 29.5 - pcv_shift - suscept + float(rng.normal(0, 1.5)))), 1)
            hb = round(pcv * 3.35 + float(rng.normal(0, 3.0)), 1)
            fec = int(max(50, round((350 + pcv_shift * 220 + suscept * 480 + float(rng.normal(0, 140))) / 50) * 50))
            fam = 5 if pcv < 14.5 else (4 if pcv < 18.5 else (3 if pcv < 23 else 2))
            alb = round(max(15.0, 29.0 - suscept * 1.4 - pcv_shift * 0.4 + float(rng.normal(0, 1.0))), 1)
            tp = round(max(42.0, 66.0 - suscept * 2.2 - pcv_shift * 0.6 + float(rng.normal(0, 1.8))), 1)
            eos = round(max(1.0, 3.0 + suscept * 1.3 + pcv_shift * 0.3 + float(rng.normal(0, 0.8))), 1)
            rows.append({
                "sample_id": f"BL-R{round_num}-{vid}",
                "eid": eid,
                "sampled_utc": f"{sample_date}T07:{idx % 60:02d}:00Z",
                "reported_utc": f"{sample_date}T14:00:00Z",
                "lab_id": "LAB-01",
                "pcv_pct": str(pcv),
                "hb_g_l": str(hb),
                "rbc_10e12_l": "8.2",
                "wbc_10e9_l": "8.5",
                "eos_pct": str(eos),
                "tp_g_l": str(tp),
                "alb_g_l": str(alb),
                "pepsinogen_u": "",
                "famacha": str(fam),
                "fec_epg": str(fec),
                "bcs": "2.5" if suscept > 0 else "3.0",
                "weight_kg": "54.0",
                "comment": "pale mucosa" if fam >= 4 else "",
            })
        if include_bad_row:
            rows.append({
                "sample_id": "BL-R3-ERR",
                "eid": animals[10][0],
                "sampled_utc": f"{sample_date}T07:55:00Z",
                "reported_utc": f"{sample_date}T14:00:00Z",
                "lab_id": "LAB-01",
                "pcv_pct": "99.0",  # Invalid (>60%) to demonstrate Spec 6.1 validation audit
                "hb_g_l": "100",
                "rbc_10e12_l": "8.0",
                "wbc_10e9_l": "8.0",
                "eos_pct": "3.0",
                "tp_g_l": "64.0",
                "alb_g_l": "27.0",
                "pepsinogen_u": "",
                "famacha": "2",
                "fec_epg": "250",
                "bcs": "3.0",
                "weight_kg": "55.0",
                "comment": "deliberate_out_of_range_demo_row",
            })
        return rows

    r1_rows = make_blood_round(1, "2026-06-10", pcv_shift=0.8)
    r2_rows = make_blood_round(2, "2026-07-02", pcv_shift=2.8)
    r3_demo_rows = make_blood_round(3, "2026-07-17", pcv_shift=5.6, include_bad_row=True)

    # Save Round 3 Demo CSV to disk for the live UI button / curl test
    r3_path = demo_dir / "blood_samples_round3_demo.csv"
    with open(r3_path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=list(r3_demo_rows[0].keys()))
        writer.writeheader()
        writer.writerows(r3_demo_rows)

    known_eids = {a[0] for a in animals}
    with get_conn() as conn:
        for fname, raw_rows in [("blood_samples_round1.csv", r1_rows), ("blood_samples_round2.csv", r2_rows)]:
            acc, err = validate_blood_rows(raw_rows, known_eids)
            with conn.cursor() as cur:
                cur.executemany(
                    """
                    INSERT INTO blood_sample (
                        sample_id, eid, sampled_at, reported_at, lab_id,
                        pcv_pct, hb_g_l, rbc_10e12_l, wbc_10e9_l, eos_pct,
                        tp_g_l, alb_g_l, pepsinogen_u, famacha, fec_epg, bcs, weight_kg, comment
                    ) VALUES (
                        %(sample_id)s, %(eid)s, %(sampled_at)s, %(reported_at)s, %(lab_id)s,
                        %(pcv_pct)s, %(hb_g_l)s, %(rbc_10e12_l)s, %(wbc_10e9_l)s, %(eos_pct)s,
                        %(tp_g_l)s, %(alb_g_l)s, %(pepsinogen_u)s, %(famacha)s, %(fec_epg)s, %(bcs)s, %(weight_kg)s, %(comment)s
                    )
                    """,
                    acc,
                )
                cur.execute(
                    "INSERT INTO ingestion_audit (dataset_type, filename, total_rows, accepted_rows, rejected_rows, errors_json) VALUES ('blood_samples', %s, %s, %s, %s, %s::jsonb)",
                    (fname, len(raw_rows), len(acc), len(err), json.dumps(err)),
                )

        # Finalize cell_day, blood scoring, and decisions up to 2026-07-18
        pipe_final = compute_cell_and_animal_days(conn)
        scored = score_blood_samples(conn)
        decisions = generate_decisions(conn, ref_date=date(2026, 7, 18))
        print(f"[seed_demo] Done! pipeline={pipe_final}, scored={len(scored)}, decisions={len(decisions)}")


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Seed SwardSense PoC demo database & MinIO COGs")
    parser.add_argument(
        "--if-empty",
        action="store_true",
        help="Skip seeding if grid_cell table already contains rows",
    )
    args = parser.parse_args()

    if args.if_empty:
        with get_conn() as conn, conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) AS n FROM grid_cell")
            n = cur.fetchone()["n"]
        if n > 0:
            print(f"[seed_demo] Database already populated ({n} cells); skipping auto-seed.")
        else:
            run_seed()
    else:
        run_seed()
