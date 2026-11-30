import csv
import io
import json
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any
import httpx
from fastapi import FastAPI, File, HTTPException, Query, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from api.config import settings
from api.db import get_conn, get_system_settings
from api.risk_engine import (
    compute_cell_and_animal_days,
    generate_decisions,
    run_hypothesis_test,
    score_blood_samples,
)
from api.storage import ensure_buckets, list_objects
from api.validation import validate_blood_rows, validate_grass_rows, validate_grazing_rows

app = FastAPI(
    title="SwardSense PoC API",
    version="1.0.0",
    description="Automated Pasture Monitoring & Sheep Parasite-Risk Decision Support System",
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

WEB_DIR = Path("/app/web")
if WEB_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(WEB_DIR)), name="static")


class DecisionPatch(BaseModel):
    status: str
    vet_outcome: str | None = None
    reject_reason: str | None = None


class GrassMeasurementIn(BaseModel):
    measure_id: str | None = None
    date_utc: str
    pasture_id: str = "PA1"
    paddock_id: str | None = None
    lat: float
    lon: float
    height_cm: float
    method: str = "sward_stick"
    operator: str = "op01"
    note: str = ""


class SettingsUpdate(BaseModel):
    risk_model: dict[str, Any] | None = None
    sheep_scoring: dict[str, Any] | None = None
    decision_rules: dict[str, Any] | None = None


class SingleBloodIn(BaseModel):
    eid: str
    sampled_date: str
    pcv_pct: float
    fec_epg: int | None = 800
    famacha: int | None = 3
    hb_g_l: float | None = None
    alb_g_l: float | None = None
    tp_g_l: float | None = None
    eos_pct: float | None = None
    comment: str = "live_ui_entry"


class DailyWeatherIn(BaseModel):
    date: str
    t_mean: float
    precip_mm: float = 0.0
    soil_moist_pct: float = 30.0
    rh_pct: float = 78.0


class GrazingMoveIn(BaseModel):
    group_id: str = "G1"
    paddock_id: str
    in_date: str
    out_date: str
    head_count: int = 30
    entry_height_cm: float | None = None


@app.get("/")
def serve_index():
    index_path = WEB_DIR / "index.html"
    if not index_path.exists():
        return JSONResponse({"message": "SwardSense API running. Web UI not mounted."})
    return FileResponse(str(index_path))


@app.get("/health")
def health():
    postgis_ok = False
    timescale_ok = False
    minio_ok = False
    titiler_ok = False

    try:
        with get_conn() as conn, conn.cursor() as cur:
            cur.execute("SELECT extname FROM pg_extension WHERE extname IN ('postgis', 'timescaledb')")
            exts = {r["extname"] for r in cur.fetchall()}
            postgis_ok = "postgis" in exts
            timescale_ok = "timescaledb" in exts
    except Exception:
        pass

    try:
        ensure_buckets()
        minio_ok = True
    except Exception:
        pass

    try:
        r = httpx.get(f"{settings.TITILER_INTERNAL_URL}/healthz", timeout=3.0)
        titiler_ok = r.status_code == 200
    except Exception:
        pass

    return {
        "status": "ok" if (postgis_ok and timescale_ok and minio_ok) else "degraded",
        "postgis": postgis_ok,
        "timescaledb": timescale_ok,
        "minio": minio_ok,
        "titiler": titiler_ok,
    }


@app.get("/api/overview")
def api_overview(target_date: date | None = Query(default=None, alias="date")):
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute("SELECT MIN(date) AS min_d, MAX(date) AS max_d FROM cell_day")
        dr = cur.fetchone()
        min_d, max_d = dr["min_d"], dr["max_d"]
        if target_date is None:
            target_date = max_d

        cur.execute("SELECT COUNT(*) AS n FROM grid_cell")
        n_cells = cur.fetchone()["n"]
        cur.execute("SELECT COUNT(*) AS n FROM animal WHERE status != 'dead'")
        n_sheep = cur.fetchone()["n"]
        cur.execute("SELECT * FROM flight ORDER BY date_utc DESC")
        flights = cur.fetchall()

        high_pct = 0.0
        mean_h = 0.0
        mean_risk = 0.0
        if target_date:
            cur.execute(
                """
                SELECT
                    AVG(CASE WHEN risk_class = 'high' THEN 100.0 ELSE 0.0 END) AS high_pct,
                    AVG(h_med_cm) AS mean_h,
                    AVG(risk_score) AS mean_risk
                FROM cell_day
                WHERE date = %s
                """,
                (target_date,),
            )
            agg = cur.fetchone()
            high_pct = round(float(agg["high_pct"] or 0.0), 1)
            mean_h = round(float(agg["mean_h"] or 0.0), 2)
            mean_risk = round(float(agg["mean_risk"] or 0.0), 3)

        cur.execute("SELECT COUNT(*) AS n FROM decision WHERE status = 'open'")
        open_decisions = cur.fetchone()["n"]

        cur.execute(
            """
            SELECT category, COUNT(*) AS n
            FROM (
                SELECT DISTINCT ON (eid) eid, category
                FROM blood_sample
                ORDER BY eid, sampled_at DESC
            ) t
            GROUP BY category
            """
        )
        cat_counts = {r["category"] or "normal": r["n"] for r in cur.fetchall()}

        cur.execute(
            """
            SELECT paddock_id
            FROM grazing_log
            WHERE group_id = 'G1' AND lower(period)::date <= %s
            ORDER BY lower(period) DESC LIMIT 1
            """,
            (target_date or date.today(),),
        )
        g_row = cur.fetchone()

    latest_flight = flights[0] if flights else None
    return {
        "date_range": {"min": min_d.isoformat() if min_d else None, "max": max_d.isoformat() if max_d else None},
        "selected_date": target_date.isoformat() if target_date else None,
        "active_paddock": g_row["paddock_id"] if g_row else None,
        "n_cells": n_cells,
        "n_sheep": n_sheep,
        "high_risk_pct": high_pct,
        "mean_grass_cm": mean_h,
        "mean_risk": mean_risk,
        "open_decisions": open_decisions,
        "sheep_categories": cat_counts,
        "titiler_public_url": settings.TITILER_PUBLIC_URL,
        "flights": [
            {
                "flight_id": f["flight_id"],
                "date_utc": f["date_utc"].isoformat(),
                "source_note": f["source_note"],
                "crs": f["crs"],
                "gsd_cm": f["gsd_cm"],
                "ortho_uri": f["ortho_uri"],
                "chm_uri": f["chm_uri"],
                "ndvi_uri": f["ndvi_uri"],
                "stac_uri": f["stac_uri"],
                "bbox": f["bbox_json"],
                "chm_rmse_cm": f["chm_rmse_cm"],
                "chm_r2": f["chm_r2"],
                "metadata": f["metadata_json"],
            }
            for f in flights
        ],
        "latest_rmse_cm": latest_flight["chm_rmse_cm"] if latest_flight else None,
    }


@app.get("/api/map/paddocks")
def api_map_paddocks():
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            """
            SELECT paddock_id, pasture_id, zone_type, area_ha, ST_AsGeoJSON(geom)::jsonb AS geometry
            FROM paddock
            ORDER BY paddock_id
            """
        )
        pads = cur.fetchall()
        cur.execute(
            """
            SELECT zone_id, pasture_id, paddock_id, zone_type, ST_AsGeoJSON(geom)::jsonb AS geometry
            FROM zone_feature
            ORDER BY zone_id
            """
        )
        zones = cur.fetchall()

    features = []
    for p in pads:
        features.append({
            "type": "Feature",
            "properties": {
                "feature_kind": "paddock",
                "id": p["paddock_id"],
                "paddock_id": p["paddock_id"],
                "zone_type": p["zone_type"],
                "area_ha": p["area_ha"],
            },
            "geometry": p["geometry"],
        })
    for z in zones:
        features.append({
            "type": "Feature",
            "properties": {
                "feature_kind": "zone",
                "id": z["zone_id"],
                "paddock_id": z["paddock_id"],
                "zone_type": z["zone_type"],
            },
            "geometry": z["geometry"],
        })
    return {"type": "FeatureCollection", "features": features}


@app.get("/api/map/cells")
def api_map_cells(target_date: date | None = Query(default=None, alias="date")):
    with get_conn() as conn, conn.cursor() as cur:
        if target_date is None:
            cur.execute("SELECT MAX(date) AS max_d FROM cell_day")
            target_date = cur.fetchone()["max_d"]
        if target_date is None:
            return {"type": "FeatureCollection", "features": []}

        cur.execute(
            """
            SELECT
                cd.*, ST_AsGeoJSON(gc.geom)::jsonb AS geometry
            FROM cell_day cd
            JOIN grid_cell gc ON gc.cell_id = cd.cell_id
            WHERE cd.date = %s
            ORDER BY cd.cell_id
            """,
            (target_date,),
        )
        rows = cur.fetchall()

    features = []
    for r in rows:
        geom = r.pop("geometry")
        r["date"] = r["date"].isoformat()
        features.append({"type": "Feature", "properties": r, "geometry": geom})
    return {"type": "FeatureCollection", "date": target_date.isoformat(), "features": features}


@app.get("/api/map/dung")
def api_map_dung(flight_id: str | None = None):
    with get_conn() as conn, conn.cursor() as cur:
        if not flight_id:
            cur.execute("SELECT flight_id FROM flight ORDER BY date_utc DESC LIMIT 1")
            fr = cur.fetchone()
            flight_id = fr["flight_id"] if fr else None
        if not flight_id:
            return {"type": "FeatureCollection", "features": []}
        cur.execute(
            """
            SELECT dung_id, flight_id, confidence, ST_AsGeoJSON(geom)::jsonb AS geometry
            FROM dung_point
            WHERE flight_id = %s
            """,
            (flight_id,),
        )
        rows = cur.fetchall()
    return {
        "type": "FeatureCollection",
        "features": [
            {"type": "Feature", "properties": {"dung_id": r["dung_id"], "confidence": r["confidence"]}, "geometry": r["geometry"]}
            for r in rows
        ],
    }


@app.get("/paddocks/{paddock_id}/risk")
def get_paddock_risk(paddock_id: str, target_date: date | None = Query(default=None, alias="date")):
    with get_conn() as conn, conn.cursor() as cur:
        if target_date is None:
            cur.execute("SELECT MAX(date) AS max_d FROM cell_day")
            target_date = cur.fetchone()["max_d"]
        cur.execute(
            """
            SELECT
                COUNT(*) AS n_cells,
                PERCENTILE_CONT(0.8) WITHIN GROUP (ORDER BY risk_score) AS risk_p80,
                PERCENTILE_CONT(0.8) WITHIN GROUP (ORDER BY risk_7d_score) AS risk_7d_p80,
                AVG(CASE WHEN risk_class = 'high' THEN 1.0 ELSE 0.0 END) AS share_high,
                PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY h_med_cm) AS h_med_cm,
                MAX(days_since_grazed) AS rest_days
            FROM cell_day
            WHERE paddock_id = %s AND date = %s
            """,
            (paddock_id, target_date),
        )
        row = cur.fetchone()
    if not row or row["n_cells"] == 0:
        raise HTTPException(status_code=404, detail=f"No risk data for paddock {paddock_id}")
    return {
        "paddock_id": paddock_id,
        "date": target_date.isoformat(),
        "n_cells": row["n_cells"],
        "risk_p80": round(float(row["risk_p80"]), 3),
        "risk_7d_p80": round(float(row["risk_7d_p80"]), 3),
        "share_high_risk_area": round(float(row["share_high"]), 3),
        "median_grass_height_cm": round(float(row["h_med_cm"]), 2),
        "rest_days": row["rest_days"],
    }


@app.get("/api/animals")
def list_animals():
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            """
            SELECT
                a.eid, a.visual_id, a.sex, a.birth_date, a.breed, a.status, a.group_id,
                b.sample_id, b.sampled_at, b.pcv_pct, b.hb_g_l, b.alb_g_l, b.tp_g_l, b.eos_pct,
                b.famacha, b.fec_epg, b.category, b.points, b.top_factors
            FROM animal a
            LEFT JOIN LATERAL (
                SELECT * FROM blood_sample bs
                WHERE bs.eid = a.eid
                ORDER BY bs.sampled_at DESC
                LIMIT 1
            ) b ON TRUE
            ORDER BY COALESCE(b.points, -1) DESC, a.visual_id
            """
        )
        rows = cur.fetchall()
    for r in rows:
        if r["birth_date"]:
            r["birth_date"] = r["birth_date"].isoformat()
        if r["sampled_at"]:
            r["sampled_at"] = r["sampled_at"].isoformat()
        for k in ("pcv_pct", "hb_g_l", "alb_g_l", "tp_g_l", "eos_pct"):
            if r[k] is not None:
                r[k] = float(r[k])
    return {"animals": rows}


@app.get("/animals/{eid}/status")
def get_animal_status(eid: str):
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute("SELECT * FROM animal WHERE eid = %s", (eid,))
        animal = cur.fetchone()
        if not animal:
            raise HTTPException(status_code=404, detail=f"Animal {eid} not found")
        cur.execute("SELECT * FROM blood_sample WHERE eid = %s ORDER BY sampled_at ASC", (eid,))
        samples = cur.fetchall()
        cur.execute(
            """
            SELECT date, paddock_id, exposure_mean, exposure_max, h_p10_paddock_cm, short_grass_day
            FROM animal_day
            WHERE eid = %s
            ORDER BY date ASC
            """,
            (eid,),
        )
        exposures = cur.fetchall()

    if animal.get("birth_date"):
        animal["birth_date"] = animal["birth_date"].isoformat()
    if animal.get("group_from"):
        animal["group_from"] = animal["group_from"].isoformat()

    for s in samples:
        s["sampled_at"] = s["sampled_at"].isoformat()
        if s["reported_at"]:
            s["reported_at"] = s["reported_at"].isoformat()
        for k in ("pcv_pct", "hb_g_l", "rbc_10e12_l", "wbc_10e9_l", "eos_pct", "tp_g_l", "alb_g_l", "pepsinogen_u", "bcs", "weight_kg"):
            if s[k] is not None:
                s[k] = float(s[k])

    for e in exposures:
        e["date"] = e["date"].isoformat()

    return {
        "animal": animal,
        "latest_sample": samples[-1] if samples else None,
        "samples": samples,
        "exposure_history": exposures,
    }


@app.get("/decisions")
def get_decisions(status: str | None = None):
    with get_conn() as conn, conn.cursor() as cur:
        if status and status != "all":
            cur.execute("SELECT * FROM decision WHERE status = %s ORDER BY created_utc DESC, decision_id DESC", (status,))
        else:
            cur.execute("SELECT * FROM decision ORDER BY created_utc DESC, decision_id DESC")
        rows = cur.fetchall()
    for r in rows:
        r["created_utc"] = r["created_utc"].isoformat()
        r["updated_utc"] = r["updated_utc"].isoformat()
    return {"decisions": rows}


@app.patch("/decisions/{decision_id}")
def patch_decision(decision_id: str, body: DecisionPatch):
    allowed = {"open", "confirmed", "rejected", "done"}
    if body.status not in allowed:
        raise HTTPException(status_code=400, detail=f"status must be one of {sorted(allowed)}")

    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            """
            UPDATE decision
            SET status = %s,
                vet_outcome = COALESCE(%s, vet_outcome),
                reject_reason = COALESCE(%s, reject_reason),
                updated_utc = now()
            WHERE decision_id = %s
            RETURNING *
            """,
            (body.status, body.vet_outcome, body.reject_reason, decision_id),
        )
        updated = cur.fetchone()
    if not updated:
        raise HTTPException(status_code=404, detail="Decision not found")
    updated["created_utc"] = updated["created_utc"].isoformat()
    updated["updated_utc"] = updated["updated_utc"].isoformat()
    return updated


@app.post("/blood-samples")
async def post_blood_samples(file: UploadFile = File(...)):
    content = (await file.read()).decode("utf-8-sig")
    reader = csv.DictReader(io.StringIO(content))
    rows = list(reader)

    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT eid FROM animal")
            known_eids = {r["eid"] for r in cur.fetchall()}

        accepted, errors = validate_blood_rows(rows, known_eids)

        with conn.cursor() as cur:
            if accepted:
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
                    ON CONFLICT (sample_id) DO UPDATE SET
                        pcv_pct = EXCLUDED.pcv_pct,
                        hb_g_l = EXCLUDED.hb_g_l,
                        eos_pct = EXCLUDED.eos_pct,
                        tp_g_l = EXCLUDED.tp_g_l,
                        alb_g_l = EXCLUDED.alb_g_l,
                        famacha = EXCLUDED.famacha,
                        fec_epg = EXCLUDED.fec_epg,
                        comment = EXCLUDED.comment
                    """,
                    accepted,
                )
            cur.execute(
                """
                INSERT INTO ingestion_audit (dataset_type, filename, total_rows, accepted_rows, rejected_rows, errors_json)
                VALUES ('blood_samples', %s, %s, %s, %s, %s::jsonb)
                """,
                (file.filename, len(rows), len(accepted), len(errors), json.dumps(errors)),
            )

        scored = score_blood_samples(conn, [r["sample_id"] for r in accepted]) if accepted else []
        latest_d = max((r["sampled_at"].date() for r in accepted), default=None)
        decisions = generate_decisions(conn, ref_date=latest_d) if accepted else []

    return {
        "dataset": "blood_samples",
        "filename": file.filename,
        "total_rows": len(rows),
        "accepted_rows": len(accepted),
        "rejected_rows": len(errors),
        "errors": errors,
        "scored_count": len(scored),
        "new_decisions": len(decisions),
    }


@app.post("/api/demo/upload-round3")
def upload_demo_round3():
    """One-click class demo trigger: ingests pre-packaged Round 3 blood CSV with 1 bad row + 2 critical cases."""
    demo_csv = Path("/app/data/demo_uploads/blood_samples_round3_demo.csv")
    if not demo_csv.exists():
        raise HTTPException(status_code=404, detail="Demo CSV not found. Run seed_demo.py first.")
    with open(demo_csv, "r", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))

    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT eid FROM animal")
            known_eids = {r["eid"] for r in cur.fetchall()}

        accepted, errors = validate_blood_rows(rows, known_eids)
        with conn.cursor() as cur:
            if accepted:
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
                    ON CONFLICT (sample_id) DO UPDATE SET
                        pcv_pct = EXCLUDED.pcv_pct, hb_g_l = EXCLUDED.hb_g_l,
                        famacha = EXCLUDED.famacha, fec_epg = EXCLUDED.fec_epg
                    """,
                    accepted,
                )
            cur.execute(
                """
                INSERT INTO ingestion_audit (dataset_type, filename, total_rows, accepted_rows, rejected_rows, errors_json)
                VALUES ('blood_samples', %s, %s, %s, %s, %s::jsonb)
                """,
                (demo_csv.name, len(rows), len(accepted), len(errors), json.dumps(errors)),
            )

        scored = score_blood_samples(conn, [r["sample_id"] for r in accepted]) if accepted else []
        decisions = generate_decisions(conn) if accepted else []

    return {
        "filename": demo_csv.name,
        "total_rows": len(rows),
        "accepted_rows": len(accepted),
        "rejected_rows": len(errors),
        "errors": errors,
        "scored_count": len(scored),
        "decisions_evaluated": len(decisions),
    }


@app.post("/grass-measurements")
def post_grass_measurement(item: GrassMeasurementIn):
    rows = [item.model_dump()]
    accepted, errors = validate_grass_rows(rows)
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO ingestion_audit (dataset_type, filename, total_rows, accepted_rows, rejected_rows, errors_json)
            VALUES ('grass_measurements', 'api_json', %s, %s, %s, %s::jsonb)
            """,
            (1, len(accepted), len(errors), json.dumps(errors)),
        )
        if not accepted:
            raise HTTPException(status_code=422, detail={"errors": errors})
        r = accepted[0]
        cur.execute(
            """
            INSERT INTO grass_measurement (measure_id, date_utc, pasture_id, paddock_id, lat, lon, height_cm, method, operator, note, geom)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, ST_SetSRID(ST_MakePoint(%s, %s), 4326))
            ON CONFLICT (measure_id) DO UPDATE SET height_cm = EXCLUDED.height_cm
            """,
            (r["measure_id"], r["date_utc"], r["pasture_id"], r["paddock_id"], r["lat"], r["lon"], r["height_cm"], r["method"], r["operator"], r["note"], r["lon"], r["lat"]),
        )
        pipe_res = compute_cell_and_animal_days(conn)
        decs = generate_decisions(conn)
    return {"accepted": 1, "measure_id": accepted[0]["measure_id"], "recomputed": pipe_res, "decisions_evaluated": len(decs)}


@app.post("/api/blood-sample")
def post_single_blood_sample(body: SingleBloodIn):
    sample_id = f"BL-LIVE-{body.sampled_date}-{body.eid[-4:]}-{int(datetime.now(timezone.utc).timestamp()) % 10000}"
    hb = body.hb_g_l if body.hb_g_l is not None else round(body.pcv_pct * 3.35, 1)
    raw_row = {
        "sample_id": sample_id,
        "eid": body.eid,
        "sampled_utc": f"{body.sampled_date}T08:00:00Z",
        "reported_utc": f"{body.sampled_date}T12:00:00Z",
        "lab_id": "LIVE-UI",
        "pcv_pct": str(body.pcv_pct),
        "hb_g_l": str(hb),
        "eos_pct": str(body.eos_pct) if body.eos_pct is not None else "4.5",
        "tp_g_l": str(body.tp_g_l) if body.tp_g_l is not None else "62.0",
        "alb_g_l": str(body.alb_g_l) if body.alb_g_l is not None else "26.0",
        "famacha": str(body.famacha) if body.famacha is not None else "",
        "fec_epg": str(body.fec_epg) if body.fec_epg is not None else "",
        "comment": body.comment,
    }
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT eid FROM animal")
            known_eids = {r["eid"] for r in cur.fetchall()}
        accepted, errors = validate_blood_rows([raw_row], known_eids)
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO ingestion_audit (dataset_type, filename, total_rows, accepted_rows, rejected_rows, errors_json)
                VALUES ('blood_samples', 'live_single_entry', 1, %s, %s, %s::jsonb)
                """,
                (len(accepted), len(errors), json.dumps(errors)),
            )
            if not accepted:
                raise HTTPException(status_code=422, detail={"errors": errors})
            cur.execute(
                """
                INSERT INTO blood_sample (
                    sample_id, eid, sampled_at, reported_at, lab_id,
                    pcv_pct, hb_g_l, eos_pct, tp_g_l, alb_g_l, famacha, fec_epg, comment
                ) VALUES (
                    %(sample_id)s, %(eid)s, %(sampled_at)s, %(reported_at)s, %(lab_id)s,
                    %(pcv_pct)s, %(hb_g_l)s, %(eos_pct)s, %(tp_g_l)s, %(alb_g_l)s, %(famacha)s, %(fec_epg)s, %(comment)s
                )
                """,
                accepted[0],
            )
        scored = score_blood_samples(conn, [sample_id])
        decs = generate_decisions(conn, ref_date=accepted[0]["sampled_at"].date())
    return {"accepted": 1, "sample": scored[0] if scored else None, "decisions_evaluated": len(decs)}


@app.post("/api/weather")
def post_daily_weather(body: DailyWeatherIn):
    errors = []
    try:
        d = date.fromisoformat(body.date)
    except ValueError:
        errors.append({"row": 1, "field": "date", "message": "Invalid ISO date"})
        d = None
    if not (-30.0 <= body.t_mean <= 45.0):
        errors.append({"row": 1, "field": "t_mean", "message": "t_mean must be in [-30, 45]"})
    if not (0.0 <= body.precip_mm <= 200.0):
        errors.append({"row": 1, "field": "precip_mm", "message": "precip_mm must be in [0, 200]"})
    if not (5.0 <= body.soil_moist_pct <= 70.0):
        errors.append({"row": 1, "field": "soil_moist_pct", "message": "soil_moist_pct must be in [5, 70]"})
    if not (10.0 <= body.rh_pct <= 100.0):
        errors.append({"row": 1, "field": "rh_pct", "message": "rh_pct must be in [10, 100]"})

    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO ingestion_audit (dataset_type, filename, total_rows, accepted_rows, rejected_rows, errors_json)
                VALUES ('weather', 'live_weather_entry', 1, %s, %s, %s::jsonb)
                """,
                (0 if errors else 1, 1 if errors else 0, json.dumps(errors)),
            )
            if errors:
                raise HTTPException(status_code=422, detail={"errors": errors})

            hourly_rows = []
            for h in range(24):
                ts = datetime(d.year, d.month, d.day, h, 0, tzinfo=timezone.utc)
                rain_h = round(body.precip_mm / 4.0, 2) if (body.precip_mm > 0 and 4 <= h < 8) else 0.0
                hourly_rows.append(("WS-PA1", ts, body.t_mean, body.rh_pct, rain_h, 2.2, 220.0, 30.0 if body.precip_mm > 0 else 5.0, body.soil_moist_pct, body.t_mean - 1.0))
            cur.executemany(
                """
                INSERT INTO weather_hourly (station_id, ts_utc, t_air_c, rh_pct, precip_mm, wind_ms, solar_wm2, leaf_wet_min, soil_moist_10cm_pct, soil_t_10cm_c)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (station_id, ts_utc) DO UPDATE SET
                    t_air_c = EXCLUDED.t_air_c, rh_pct = EXCLUDED.rh_pct,
                    precip_mm = EXCLUDED.precip_mm, soil_moist_10cm_pct = EXCLUDED.soil_moist_10cm_pct
                """,
                hourly_rows,
            )
        pipe_res = compute_cell_and_animal_days(conn)
        decs = generate_decisions(conn, ref_date=d)
    return {"accepted": 1, "date": body.date, "recomputed": pipe_res, "decisions_evaluated": len(decs)}


@app.post("/api/grazing-move")
def post_grazing_move(body: GrazingMoveIn):
    gid = f"GR-LIVE-{int(datetime.now(timezone.utc).timestamp()) % 100000}"
    raw_row = {
        "grazing_id": gid,
        "group_id": body.group_id,
        "pasture_id": "PA1",
        "paddock_id": body.paddock_id,
        "in_utc": f"{body.in_date}T06:00:00Z",
        "out_utc": f"{body.out_date}T18:00:00Z",
        "head_count": str(body.head_count),
        "entry_height_cm": str(body.entry_height_cm) if body.entry_height_cm is not None else "",
        "exit_height_cm": "",
    }
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT paddock_id FROM paddock")
            known_pads = {r["paddock_id"] for r in cur.fetchall()}
        accepted, errors = validate_grazing_rows([raw_row], known_pads)
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO ingestion_audit (dataset_type, filename, total_rows, accepted_rows, rejected_rows, errors_json)
                VALUES ('grazing_log', 'live_grazing_move', 1, %s, %s, %s::jsonb)
                """,
                (len(accepted), len(errors), json.dumps(errors)),
            )
            if not accepted:
                raise HTTPException(status_code=422, detail={"errors": errors})
            cur.execute(
                """
                INSERT INTO grazing_log (grazing_id, group_id, pasture_id, paddock_id, period, head_count, entry_height_cm, exit_height_cm)
                VALUES (%(grazing_id)s, %(group_id)s, %(pasture_id)s, %(paddock_id)s, tstzrange(%(in_utc)s, %(out_utc)s), %(head_count)s, %(entry_height_cm)s, %(exit_height_cm)s)
                """,
                accepted[0],
            )
        pipe_res = compute_cell_and_animal_days(conn)
        decs = generate_decisions(conn)
    return {"accepted": 1, "grazing_id": gid, "recomputed": pipe_res, "decisions_evaluated": len(decs)}


@app.get("/api/analytics/timeseries")
def api_analytics_timeseries(target_date: date | None = Query(default=None, alias="date")):
    with get_conn() as conn:
        with conn.cursor() as cur:
            if target_date is None:
                cur.execute("SELECT MAX(date) AS max_d FROM cell_day")
                target_date = cur.fetchone()["max_d"]

            cur.execute(
                """
                SELECT date, ROUND(t_mean::numeric, 1) AS t_mean, ROUND(precip_sum::numeric, 1) AS precip_sum,
                       ROUND(soil_moist_mean::numeric, 1) AS soil_moist_mean, ROUND(gdd::numeric, 1) AS gdd
                FROM weather_daily
                ORDER BY date ASC
                """
            )
            weather = [
                {
                    "date": r["date"].isoformat(),
                    "t_mean": float(r["t_mean"] or 0),
                    "precip_sum": float(r["precip_sum"] or 0),
                    "soil_moist_mean": float(r["soil_moist_mean"] or 0),
                    "gdd": float(r["gdd"] or 0),
                }
                for r in cur.fetchall()
            ]

            cur.execute(
                """
                SELECT
                    date,
                    ROUND(AVG(h_med_cm)::numeric, 2) AS mean_h_cm,
                    ROUND((PERCENTILE_CONT(0.8) WITHIN GROUP (ORDER BY risk_score))::numeric, 3) AS p80_risk,
                    ROUND((PERCENTILE_CONT(0.8) WITHIN GROUP (ORDER BY risk_7d_score))::numeric, 3) AS p80_7d_risk,
                    ROUND(AVG(CASE WHEN risk_class = 'high' THEN 100.0 ELSE 0.0 END)::numeric, 1) AS high_risk_pct
                FROM cell_day
                GROUP BY date
                ORDER BY date ASC
                """
            )
            pasture_daily = [
                {
                    "date": r["date"].isoformat(),
                    "mean_h_cm": float(r["mean_h_cm"] or 0),
                    "p80_risk": float(r["p80_risk"] or 0),
                    "p80_7d_risk": float(r["p80_7d_risk"] or 0),
                    "high_risk_pct": float(r["high_risk_pct"] or 0),
                }
                for r in cur.fetchall()
            ]

            cur.execute(
                """
                SELECT
                    sampled_at::date AS sdate,
                    COUNT(*) AS n,
                    ROUND(AVG(pcv_pct)::numeric, 1) AS pcv_mean,
                    ROUND((PERCENTILE_CONT(0.1) WITHIN GROUP (ORDER BY pcv_pct))::numeric, 1) AS pcv_p10,
                    ROUND(AVG(fec_epg)::numeric, 0) AS fec_mean,
                    SUM(CASE WHEN category IN ('action', 'critical') THEN 1 ELSE 0 END) AS flagged_count
                FROM blood_sample
                WHERE pcv_pct IS NOT NULL
                GROUP BY sampled_at::date
                ORDER BY sdate ASC
                """
            )
            blood_rounds = [
                {
                    "date": r["sdate"].isoformat(),
                    "n": r["n"],
                    "pcv_mean": float(r["pcv_mean"] or 0),
                    "pcv_p10": float(r["pcv_p10"] or 0),
                    "fec_mean": int(r["fec_mean"] or 0),
                    "flagged_count": int(r["flagged_count"] or 0),
                }
                for r in cur.fetchall()
            ]

            paddock_snapshot = []
            if target_date:
                cur.execute(
                    """
                    SELECT
                        paddock_id,
                        ROUND((PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY h_med_cm))::numeric, 2) AS h_med_cm,
                        ROUND((PERCENTILE_CONT(0.8) WITHIN GROUP (ORDER BY risk_score) * 100)::numeric, 1) AS risk_p80_pct,
                        ROUND((PERCENTILE_CONT(0.8) WITHIN GROUP (ORDER BY risk_7d_score) * 100)::numeric, 1) AS risk_7d_p80_pct,
                        ROUND(AVG(CASE WHEN risk_class = 'high' THEN 100.0 ELSE 0.0 END)::numeric, 1) AS share_high_pct
                    FROM cell_day
                    WHERE date = %s AND paddock_id IS NOT NULL
                    GROUP BY paddock_id
                    ORDER BY paddock_id ASC
                    """,
                    (target_date,),
                )
                paddock_snapshot = [
                    {
                        "paddock_id": r["paddock_id"],
                        "h_med_cm": float(r["h_med_cm"] or 0),
                        "risk_p80_pct": float(r["risk_p80_pct"] or 0),
                        "risk_7d_p80_pct": float(r["risk_7d_p80_pct"] or 0),
                        "share_high_pct": float(r["share_high_pct"] or 0),
                    }
                    for r in cur.fetchall()
                ]

        hyp = run_hypothesis_test(conn)

    return {
        "selected_date": target_date.isoformat() if target_date else None,
        "weather": weather,
        "pasture_daily": pasture_daily,
        "blood_rounds": blood_rounds,
        "paddock_snapshot": paddock_snapshot,
        "hypothesis": hyp,
    }


@app.post("/grazing-log")
async def post_grazing_log(file: UploadFile = File(...)):
    content = (await file.read()).decode("utf-8-sig")
    rows = list(csv.DictReader(io.StringIO(content)))
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT paddock_id FROM paddock")
            known_pads = {r["paddock_id"] for r in cur.fetchall()}
        accepted, errors = validate_grazing_rows(rows, known_pads)
        with conn.cursor() as cur:
            if accepted:
                cur.executemany(
                    """
                    INSERT INTO grazing_log (grazing_id, group_id, pasture_id, paddock_id, period, head_count, entry_height_cm, exit_height_cm)
                    VALUES (%(grazing_id)s, %(group_id)s, %(pasture_id)s, %(paddock_id)s, tstzrange(%(in_utc)s, %(out_utc)s), %(head_count)s, %(entry_height_cm)s, %(exit_height_cm)s)
                    ON CONFLICT (grazing_id) DO UPDATE SET period = EXCLUDED.period, head_count = EXCLUDED.head_count
                    """,
                    accepted,
                )
            cur.execute(
                """
                INSERT INTO ingestion_audit (dataset_type, filename, total_rows, accepted_rows, rejected_rows, errors_json)
                VALUES ('grazing_log', %s, %s, %s, %s, %s::jsonb)
                """,
                (file.filename, len(rows), len(accepted), len(errors), json.dumps(errors)),
            )
    return {"total_rows": len(rows), "accepted_rows": len(accepted), "rejected_rows": len(errors), "errors": errors}


@app.post("/flights")
def register_flight_placeholder(payload: dict):
    """Spec 6.3 endpoint: registers a flight job or triggers HPC/local processing metadata."""
    return {"status": "accepted", "note": "Use pipeline/process_flight.py or hpc/submit_chain.sh for raw imagery.", "received": payload}


@app.post("/api/pipeline/run")
def run_daily_pipeline(target_date: date | None = Query(default=None, alias="date")):
    with get_conn() as conn:
        stats_res = compute_cell_and_animal_days(conn)
        scored = score_blood_samples(conn)
        decisions = generate_decisions(conn, ref_date=target_date)
    return {"pipeline": stats_res, "scored_samples": len(scored), "decisions": len(decisions)}


@app.get("/api/hypothesis")
def api_hypothesis():
    with get_conn() as conn:
        return run_hypothesis_test(conn)


@app.get("/api/settings")
def api_get_settings():
    with get_conn() as conn:
        return get_system_settings(conn)


@app.put("/api/settings")
def api_put_settings(body: SettingsUpdate):
    with get_conn() as conn, conn.cursor() as cur:
        for key in ("risk_model", "sheep_scoring", "decision_rules"):
            val = getattr(body, key)
            if val is not None:
                cur.execute(
                    """
                    UPDATE system_settings
                    SET value = value || %s::jsonb, updated_utc = now()
                    WHERE key = %s
                    """,
                    (json.dumps(val), key),
                )
        stats_res = compute_cell_and_animal_days(conn)
        scored = score_blood_samples(conn)
        decisions = generate_decisions(conn)
        updated = get_system_settings(conn)
    return {"settings": updated, "recomputed": stats_res, "scored": len(scored), "decisions": len(decisions)}


@app.get("/api/audit")
def api_audit():
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute("SELECT * FROM ingestion_audit ORDER BY created_utc DESC LIMIT 30")
        rows = cur.fetchall()
    for r in rows:
        r["created_utc"] = r["created_utc"].isoformat()
    return {"audits": rows}


@app.get("/api/cloud/inspect")
def api_cloud_inspect():
    """Live inspection data for the Cloud & HPC Architecture tab."""
    s3_objects = list_objects()
    with get_conn() as conn, conn.cursor() as cur:
        counts = {}
        for tbl in ("paddock", "grid_cell", "flight", "grass_measurement", "weather_hourly", "weather_daily", "animal", "grazing_log", "blood_sample", "dung_point", "cell_day", "animal_day", "decision", "ingestion_audit"):
            cur.execute(f"SELECT COUNT(*) AS n FROM {tbl}")
            counts[tbl] = cur.fetchone()["n"]
    return {
        "s3_bucket": settings.S3_BUCKET,
        "s3_objects": s3_objects,
        "db_table_counts": counts,
    }
