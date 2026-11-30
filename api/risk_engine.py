from datetime import date, datetime, timedelta, timezone
import json
import math
from typing import Any
import numpy as np
from scipy import stats
from api.db import get_system_settings
from api.storage import upload_json


def _clamp(x: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, x))


def _sigmoid(z: float) -> float:
    if z >= 0:
        ez = math.exp(-z)
        return 1.0 / (1.0 + ez)
    ez = math.exp(z)
    return ez / (1.0 + ez)


def rebuild_weather_daily(conn, t_base: float = 10.0) -> int:
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO weather_daily (
                station_id, date, t_mean, t_min, t_max, precip_sum, rh_mean, soil_moist_mean, gdd, wet_day
            )
            SELECT
                station_id,
                (ts_utc AT TIME ZONE 'UTC')::date AS d,
                AVG(t_air_c),
                MIN(t_air_c),
                MAX(t_air_c),
                SUM(COALESCE(precip_mm, 0)),
                AVG(rh_pct),
                AVG(soil_moist_10cm_pct),
                GREATEST(0.0, AVG(t_air_c) - %s),
                (SUM(COALESCE(precip_mm, 0)) >= 1.0 OR AVG(rh_pct) >= 85.0)
            FROM weather_hourly
            GROUP BY station_id, (ts_utc AT TIME ZONE 'UTC')::date
            ON CONFLICT (station_id, date) DO UPDATE SET
                t_mean = EXCLUDED.t_mean,
                t_min = EXCLUDED.t_min,
                t_max = EXCLUDED.t_max,
                precip_sum = EXCLUDED.precip_sum,
                rh_mean = EXCLUDED.rh_mean,
                soil_moist_mean = EXCLUDED.soil_moist_mean,
                gdd = EXCLUDED.gdd,
                wet_day = EXCLUDED.wet_day
            """,
            (t_base,),
        )
        return cur.rowcount


def _load_weather_map(conn) -> dict[date, dict]:
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT date, t_mean, precip_sum, soil_moist_mean, gdd, wet_day
            FROM weather_daily
            ORDER BY date
            """
        )
        rows = cur.fetchall()
    return {r["date"]: r for r in rows}


def _load_grazing_by_day(conn, dates: list[date]) -> tuple[dict[tuple[str, date], int], dict[date, str]]:
    """Return ((paddock_id, date) -> head_count) and (date -> primary paddock_id for G1)."""
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT paddock_id, group_id, lower(period)::date AS d_in, upper(period)::date AS d_out, head_count
            FROM grazing_log
            ORDER BY lower(period)
            """
        )
        logs = cur.fetchall()

    pad_day_heads: dict[tuple[str, date], int] = {}
    g1_pad_day: dict[date, str] = {}
    for d in dates:
        for lg in logs:
            if lg["d_in"] <= d < lg["d_out"]:
                key = (lg["paddock_id"], d)
                pad_day_heads[key] = pad_day_heads.get(key, 0) + (lg["head_count"] or 0)
                if lg["group_id"] == "G1":
                    g1_pad_day[d] = lg["paddock_id"]
    return pad_day_heads, g1_pad_day


def compute_cell_and_animal_days(conn, target_dates: list[date] | None = None) -> dict[str, Any]:
    """
    Spec 4.1 & 3.1-3.4: Rebuilds cell_day (10x10m cells x day) and animal_day.
    Uses latest flight before/on day t + daily grass growth/grazing interpolation + D2 corrections.
    """
    cfg = get_system_settings(conn)
    rm = cfg["risk_model"]
    t_base = float(rm.get("t_base", 10.0))
    rebuild_weather_daily(conn, t_base=t_base)

    weather = _load_weather_map(conn)
    if not weather:
        return {"days_computed": 0, "cells": 0}

    all_dates = sorted(weather.keys())
    if target_dates is None:
        target_dates = all_dates

    with conn.cursor() as cur:
        cur.execute("SELECT cell_id, pasture_id, paddock_id, zone_type FROM grid_cell ORDER BY cell_id")
        cells = cur.fetchall()
        if not cells:
            return {"days_computed": 0, "cells": 0}

        cur.execute("SELECT flight_id, date_utc::date AS fdate FROM flight ORDER BY date_utc")
        flights = cur.fetchall()

        # Preload drone-aggregated baseline cell stats per flight (stored temporarily or already in cell_day on flight days)
        cur.execute(
            """
            SELECT cell_id, date, h_med_cm, h_p10_cm, share_below5cm, ndvi, dung_per_100m2
            FROM cell_day
            WHERE h_source = 'drone'
            ORDER BY date, cell_id
            """
        )
        drone_rows = cur.fetchall()

        cur.execute("SELECT AVG(fec_epg) AS mean_fec FROM blood_sample WHERE fec_epg IS NOT NULL")
        fec_row = cur.fetchone()
        mean_fec = float(fec_row["mean_fec"]) if fec_row and fec_row["mean_fec"] else 750.0

        cur.execute(
            """
            SELECT paddock_id, date_utc::date AS mdate, AVG(height_cm) AS avg_h
            FROM grass_measurement
            WHERE COALESCE(note, '') != 'w_transect_cal' AND paddock_id IS NOT NULL
            GROUP BY paddock_id, date_utc::date
            """
        )
        manual_gm_rows = cur.fetchall()

        cur.execute("SELECT eid, group_id FROM animal WHERE status != 'dead'")
        animals = cur.fetchall()

    manual_gm: dict[tuple[str, date], float] = {
        (r["paddock_id"], r["mdate"]): float(r["avg_h"]) for r in manual_gm_rows
    }

    # Map flight date -> cell_id -> drone baseline stats
    drone_by_date: dict[date, dict[str, dict]] = {}
    for r in drone_rows:
        drone_by_date.setdefault(r["date"], {})[r["cell_id"]] = r
    flight_dates = sorted(drone_by_date.keys())

    pad_day_heads, g1_pad_day = _load_grazing_by_day(conn, all_dates)

    # Track per-cell state across all_dates so 60-day history & rest days accumulate accurately
    cell_ids = [c["cell_id"] for c in cells]
    cell_meta = {c["cell_id"]: c for c in cells}

    # Count cells per paddock for sheep_days distribution
    pad_cell_counts: dict[str, int] = {}
    for c in cells:
        p = c["paddock_id"] or "NONE"
        pad_cell_counts[p] = pad_cell_counts.get(p, 0) + 1

    # Maintain rolling height & grazing history
    h_med_state: dict[str, float] = {}
    h_p10_state: dict[str, float] = {}
    share5_state: dict[str, float] = {}
    ndvi_state: dict[str, float] = {}
    dung_state: dict[str, float] = {}
    last_flight_date: date | None = None
    last_grazed_date: dict[str, date | None] = {cid: None for cid in cell_ids}
    sheep_days_hist: dict[str, list[float]] = {cid: [] for cid in cell_ids}

    # Initialize from earliest available drone flight
    init_flight = drone_by_date[flight_dates[0]] if flight_dates else {}
    for cid in cell_ids:
        if cid in init_flight:
            d0 = init_flight[cid]
            h_med_state[cid] = float(d0["h_med_cm"] or 9.0)
            h_p10_state[cid] = float(d0["h_p10_cm"] or 7.0)
            share5_state[cid] = float(d0["share_below5cm"] or 0.1)
            ndvi_state[cid] = float(d0["ndvi"] or 0.65)
            dung_state[cid] = float(d0["dung_per_100m2"] or 1.0)
        else:
            h_med_state[cid] = 9.0
            h_p10_state[cid] = 7.0
            share5_state[cid] = 0.1
            ndvi_state[cid] = 0.65
            dung_state[cid] = 1.0

    w0 = float(rm["w0"])
    w_h = float(rm["w_h"])
    w_w = float(rm["w_w"])
    w_k = float(rm["w_k"])
    w_m = float(rm["w_m"])
    w_z = float(rm["w_z"])
    w_r = float(rm["w_r"])
    h_ref = float(rm["h_ref"])
    risk_low = float(rm["risk_low"])
    risk_high = float(rm["risk_high"])
    model_ver = rm.get("model_version", "pr-1.3.0")

    target_set = set(target_dates)
    cell_day_records = []
    daily_pad_stats: dict[tuple[date, str], dict] = {}

    for d_idx, d in enumerate(all_dates):
        wd = weather[d]
        t_mean = float(wd["t_mean"] or 14.0)
        sm = float(wd["soil_moist_mean"] or 28.0)

        # Weather window [t-28; t-7]
        gdd_7_28 = 0.0
        wet_days_7_28 = 0
        for offset in range(7, 29):
            prev_d = d - timedelta(days=offset)
            if prev_d in weather:
                gdd_7_28 += float(weather[prev_d]["gdd"] or 0.0)
                if weather[prev_d]["wet_day"]:
                    wet_days_7_28 += 1

        # 7-day mean temp for rest attenuation
        t7_vals = [float(weather[d - timedelta(days=o)]["t_mean"] or 14.0) for o in range(7) if (d - timedelta(days=o)) in weather]
        t7 = sum(t7_vals) / max(1, len(t7_vals))

        # Check if d is a flight day
        is_flight = d in drone_by_date
        if is_flight:
            last_flight_date = d
            for cid, dr in drone_by_date[d].items():
                h_med_state[cid] = float(dr["h_med_cm"])
                h_p10_state[cid] = float(dr["h_p10_cm"])
                share5_state[cid] = float(dr["share_below5cm"])
                ndvi_state[cid] = float(dr["ndvi"] or ndvi_state[cid])
                dung_state[cid] = float(dr["dung_per_100m2"] or 0.0)
        else:
            # Interpolate grass growth and grazing between flights
            f_t = _clamp((t_mean - 4.0) / 11.0, 0.0, 1.0)
            f_m_grow = _clamp((sm - 10.0) / 20.0, 0.15, 1.0)
            for cid in cell_ids:
                meta = cell_meta[cid]
                pad = meta["paddock_id"]
                heads = pad_day_heads.get((pad, d), 0)
                n_pad_cells = max(1, pad_cell_counts.get(pad or "NONE", 1))
                # Approx 1.8 kg DM/head/day; 10x10m cell ~100 m2 * 12.5 kg/ha/cm -> ~0.35 cm drawdown under full flock
                graze_cm = (heads * 1.8) / (n_pad_cells * 12.5 * 0.25) if heads > 0 else 0.0
                if meta["zone_type"] in ("water", "shade", "gate"):
                    graze_cm *= 1.45
                grow_cm = 0.28 * f_t * f_m_grow * max(0.0, 1.0 - h_med_state[cid] / 22.0)
                h_med_state[cid] = _clamp(h_med_state[cid] + grow_cm - graze_cm, 1.0, 24.0)
                if pad and (pad, d) in manual_gm:
                    # Spec 3.1: ground measurement corrects height estimate between flights
                    h_med_state[cid] = _clamp(manual_gm[(pad, d)], 0.5, 30.0)
                h_p10_state[cid] = _clamp(h_med_state[cid] - 1.6, 0.8, 22.0)
                # Update share below h_ref smoothly
                share5_state[cid] = _clamp((h_ref + 2.0 - h_med_state[cid]) / 4.5, 0.0, 1.0)

        h_age = (d - last_flight_date).days if last_flight_date else 0
        has_ground_today = any(pad_k[1] == d for pad_k in manual_gm)
        h_source = "drone" if is_flight else ("ground_d2" if has_ground_today else "model_interp")

        f_w = _clamp(gdd_7_28 / 200.0, 0.0, 1.0) * _clamp(wet_days_7_28 / 10.0, 0.0, 1.0)

        pad_risks: dict[str, list[float]] = {}
        pad_hp10s: dict[str, list[float]] = {}

        for cid in cell_ids:
            meta = cell_meta[cid]
            pad = meta["paddock_id"]
            zt = meta["zone_type"] or "paddock"
            heads = pad_day_heads.get((pad, d), 0)
            n_pad_cells = max(1, pad_cell_counts.get(pad or "NONE", 1))
            sd_today = (heads / n_pad_cells) * (1.8 if zt in ("water", "shade", "gate") else 1.0)
            if heads > 0:
                last_grazed_date[cid] = d
            hist = sheep_days_hist[cid]
            hist.append(sd_today)
            if len(hist) > 60:
                hist.pop(0)

            # Contamination window [t-60; t-7]
            if len(hist) > 7:
                sd_60_7 = sum(hist[:-7])
            else:
                sd_60_7 = sum(hist)
            sheep_days_60d = sum(hist)

            lg_d = last_grazed_date[cid]
            days_rest = (d - lg_d).days if lg_d else 45

            f_h = _clamp(max(share5_state[cid], (h_ref + 2.0 - h_med_state[cid]) / 4.0), 0.0, 1.0)
            f_k = _clamp((sd_60_7 * mean_fec / 45000.0) + (dung_state[cid] / 12.0), 0.0, 1.0)
            f_m = (0.6 if zt == "wet_area" else 0.0) + 0.4 * _clamp((sm - 20.0) / 20.0, 0.0, 1.0)
            f_z = 1.0 if zt in ("water", "shade", "gate") else 0.0
            f_r = _clamp(days_rest / 60.0, 0.0, 1.0) * (1.0 if t7 > 12.0 else 0.5)

            z = w0 + w_h * f_h + w_w * f_w + w_k * f_k + w_m * f_m + w_z * f_z - w_r * f_r
            risk_score = _sigmoid(z)
            risk_class = "high" if risk_score >= risk_high else ("medium" if risk_score >= risk_low else "low")

            # 7-day forecast (Spec 5.2): assumes continued grazing if active or slight recovery if resting
            h_7d = _clamp(h_med_state[cid] - (1.8 if heads > 0 else -0.9), 1.0, 24.0)
            f_h_7d = _clamp((h_ref + 2.0 - h_7d) / 4.0, 0.0, 1.0)
            f_r_7d = f_r if heads > 0 else _clamp((days_rest + 7) / 60.0, 0.0, 1.0) * (1.0 if t7 > 12.0 else 0.5)
            z_7d = w0 + w_h * f_h_7d + w_w * min(1.0, f_w * 1.08) + w_k * f_k + w_m * f_m + w_z * f_z - w_r * f_r_7d
            risk_7d = _sigmoid(z_7d)

            if pad:
                pad_risks.setdefault(pad, []).append(risk_score)
                pad_hp10s.setdefault(pad, []).append(h_p10_state[cid])

            if d in target_set:
                cell_day_records.append((
                    cid, d, meta["pasture_id"], pad, zt,
                    round(h_med_state[cid], 2), round(h_p10_state[cid], 2), round(share5_state[cid], 3),
                    round(ndvi_state[cid], 3), round(dung_state[cid], 2), h_source, h_age,
                    round(sheep_days_60d, 1), days_rest, round(gdd_7_28, 1), wet_days_7_28, round(sm, 1),
                    round(f_h, 3), round(f_w, 3), round(f_k, 3), round(f_m, 3), round(f_z, 3), round(f_r, 3),
                    round(risk_score, 4), risk_class, round(risk_7d, 4), model_ver,
                ))

        for pad, rlist in pad_risks.items():
            hlist = pad_hp10s[pad]
            short_frac = sum(1 for hv in hlist if hv < h_ref) / max(1, len(hlist))
            daily_pad_stats[(d, pad)] = {
                "mean": sum(rlist) / len(rlist),
                "max": max(rlist),
                "hp10": float(np.median(hlist)),
                "short_frac": short_frac,
            }

    animal_day_records = []
    for d in target_dates:
        active_pad = g1_pad_day.get(d)
        if not active_pad or (d, active_pad) not in daily_pad_stats:
            continue
        pstat = daily_pad_stats[(d, active_pad)]
        for a in animals:
            animal_day_records.append((
                a["eid"], d, a["group_id"], active_pad,
                round(pstat["mean"], 4), round(pstat["max"], 4),
                round(pstat["hp10"], 2), round(pstat["short_frac"], 3),
            ))

    with conn.cursor() as cur:
        if cell_day_records:
            cur.executemany(
                """
                INSERT INTO cell_day (
                    cell_id, date, pasture_id, paddock_id, zone_type,
                    h_med_cm, h_p10_cm, share_below5cm, ndvi, dung_per_100m2,
                    h_source, h_age_days, sheep_days_60d, days_since_grazed,
                    gdd_7_28, wet_days_7_28, soil_moist_mean,
                    f_h, f_w, f_k, f_m, f_z, f_r,
                    risk_score, risk_class, risk_7d_score, model_version
                ) VALUES (
                    %s, %s, %s, %s, %s,
                    %s, %s, %s, %s, %s,
                    %s, %s, %s, %s,
                    %s, %s, %s,
                    %s, %s, %s, %s, %s, %s,
                    %s, %s, %s, %s
                )
                ON CONFLICT (cell_id, date) DO UPDATE SET
                    h_med_cm = EXCLUDED.h_med_cm,
                    h_p10_cm = EXCLUDED.h_p10_cm,
                    share_below5cm = EXCLUDED.share_below5cm,
                    ndvi = EXCLUDED.ndvi,
                    dung_per_100m2 = EXCLUDED.dung_per_100m2,
                    h_source = EXCLUDED.h_source,
                    h_age_days = EXCLUDED.h_age_days,
                    sheep_days_60d = EXCLUDED.sheep_days_60d,
                    days_since_grazed = EXCLUDED.days_since_grazed,
                    gdd_7_28 = EXCLUDED.gdd_7_28,
                    wet_days_7_28 = EXCLUDED.wet_days_7_28,
                    soil_moist_mean = EXCLUDED.soil_moist_mean,
                    f_h = EXCLUDED.f_h,
                    f_w = EXCLUDED.f_w,
                    f_k = EXCLUDED.f_k,
                    f_m = EXCLUDED.f_m,
                    f_z = EXCLUDED.f_z,
                    f_r = EXCLUDED.f_r,
                    risk_score = EXCLUDED.risk_score,
                    risk_class = EXCLUDED.risk_class,
                    risk_7d_score = EXCLUDED.risk_7d_score,
                    model_version = EXCLUDED.model_version
                """,
                cell_day_records,
            )
        if animal_day_records:
            cur.executemany(
                """
                INSERT INTO animal_day (
                    eid, date, group_id, paddock_id, exposure_mean, exposure_max, h_p10_paddock_cm, short_grass_day
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (eid, date) DO UPDATE SET
                    group_id = EXCLUDED.group_id,
                    paddock_id = EXCLUDED.paddock_id,
                    exposure_mean = EXCLUDED.exposure_mean,
                    exposure_max = EXCLUDED.exposure_max,
                    h_p10_paddock_cm = EXCLUDED.h_p10_paddock_cm,
                    short_grass_day = EXCLUDED.short_grass_day
                """,
                animal_day_records,
            )

    return {"days_computed": len(target_dates), "cell_day_rows": len(cell_day_records), "animal_day_rows": len(animal_day_records)}


def _score_band_low(val: float | None, w: float, a: float, c: float) -> tuple[int, bool]:
    if val is None:
        return 0, False
    if val < c:
        return 3, True
    if val < a:
        return 2, False
    if val < w:
        return 1, False
    return 0, False


def _score_band_high(val: float | None, w: float, a: float, c: float | None = None) -> tuple[int, bool]:
    if val is None:
        return 0, False
    if c is not None and val > c:
        return 3, True
    if val > a:
        return 2, False
    if val > w:
        return 1, False
    return 0, False


def score_blood_samples(conn, sample_ids: list[str] | None = None) -> list[dict]:
    """Spec 4.2 Stage A sheep condition scoring with top 3 factors."""
    cfg = get_system_settings(conn)
    sc = cfg["sheep_scoring"]
    rm = cfg["risk_model"]
    risk_high = float(rm.get("risk_high", 0.65))
    rule_mode = sc.get("rule_mode", "spec")

    with conn.cursor() as cur:
        cur.execute("SELECT * FROM blood_sample ORDER BY sampled_at, eid")
        all_samples = cur.fetchall()

    if not all_samples:
        return []

    # Group stats by sampling date for z-score calculation
    by_date: dict[date, list[float]] = {}
    for s in all_samples:
        if s["pcv_pct"] is not None:
            by_date.setdefault(s["sampled_at"].date(), []).append(float(s["pcv_pct"]))

    date_stats: dict[date, tuple[float, float]] = {}
    for d, vals in by_date.items():
        med = float(np.median(vals))
        sd = float(np.std(vals, ddof=1)) if len(vals) > 1 else 0.0
        date_stats[d] = (med, sd)

    # Preload animal_day exposures
    with conn.cursor() as cur:
        cur.execute("SELECT eid, date, paddock_id, exposure_max, short_grass_day FROM animal_day")
        ad_rows = cur.fetchall()

    ad_by_eid: dict[str, list[dict]] = {}
    for r in ad_rows:
        ad_by_eid.setdefault(r["eid"], []).append(r)

    prev_by_eid: dict[str, dict] = {}
    scored_results = []
    target_set = set(sample_ids) if sample_ids else None

    for s in all_samples:
        eid = s["eid"]
        sdate = s["sampled_at"].date()
        prev = prev_by_eid.get(eid)
        prev_by_eid[eid] = s

        pcv = float(s["pcv_pct"]) if s["pcv_pct"] is not None else None
        hb = float(s["hb_g_l"]) if s["hb_g_l"] is not None else None
        tp = float(s["tp_g_l"]) if s["tp_g_l"] is not None else None
        alb = float(s["alb_g_l"]) if s["alb_g_l"] is not None else None
        eos = float(s["eos_pct"]) if s["eos_pct"] is not None else None
        fec = int(s["fec_epg"]) if s["fec_epg"] is not None else None
        fam = int(s["famacha"]) if s["famacha"] is not None else None

        # [S-42; S-14] exposure window
        win_lo = sdate - timedelta(days=42)
        win_hi = sdate - timedelta(days=14)
        exp_rows = [r for r in ad_by_eid.get(eid, []) if win_lo <= r["date"] <= win_hi]
        exp_max = max((float(r["exposure_max"] or 0.0) for r in exp_rows), default=0.0)
        short_days = round(sum(float(r["short_grass_day"] or 0.0) for r in exp_rows), 1)
        pads_visited = sorted({r["paddock_id"] for r in exp_rows if r["paddock_id"]})

        if rule_mode == "tst":
            pts = 0
            crit = False
            if (pcv is not None and pcv < float(sc["pcv_critical"])) or fam == 5:
                cat, pts = "critical", 6
            elif (pcv is not None and pcv < float(sc["pcv_action"])) or fam == 4:
                cat, pts = "action", 4
            elif (pcv is not None and pcv < float(sc["pcv_watch"])) or fam == 3:
                cat, pts = "watch", 2
            else:
                cat, pts = "normal", 0
        else:
            pts = 0
            crit = False
            for val, w, a, c in [
                (pcv, float(sc["pcv_watch"]), float(sc["pcv_action"]), float(sc["pcv_critical"])),
                (hb, float(sc["hb_watch"]), float(sc["hb_action"]), float(sc["hb_critical"])),
                (tp, float(sc["tp_watch"]), float(sc["tp_action"]), float(sc["tp_critical"])),
                (alb, float(sc["alb_watch"]), float(sc["alb_action"]), float(sc["alb_critical"])),
            ]:
                p, cr = _score_band_low(val, w, a, c)
                pts += p
                crit = crit or cr

            p_eos, _ = _score_band_high(eos, float(sc["eos_watch"]), float(sc["eos_action"]), None)
            p_fec, cr_fec = _score_band_high(fec, float(sc["fec_watch"]), float(sc["fec_action"]), float(sc["fec_critical"]))
            pts += p_eos + p_fec
            crit = crit or cr_fec

            if fam is not None:
                if fam == 5:
                    pts += 3
                    crit = True
                elif fam == 4:
                    pts += 2
                elif fam == 3:
                    pts += 1

            pcv_delta = (pcv - float(prev["pcv_pct"])) if (pcv is not None and prev and prev["pcv_pct"] is not None) else None
            if pcv_delta is not None and pcv_delta <= -5.0:
                pts += 2

            med, sd = date_stats.get(sdate, (28.0, 0.0))
            if pcv is not None and sd > 0 and ((pcv - med) / sd) < -2.0:
                pts += 1

            if exp_max > risk_high:
                pts += 1

            if crit or pts >= 6:
                cat = "critical"
            elif pts >= 4:
                cat = "action"
            elif pts >= 2:
                cat = "watch"
            else:
                cat = "normal"

        # Top 3 explanatory factors (Spec 5.3)
        factors = []
        if pcv is not None:
            dv_str = f" ({pcv - float(prev['pcv_pct']):+.1f} vs {prev['sampled_at'].date()})" if (prev and prev["pcv_pct"] is not None) else ""
            factors.append(f"PCV {pcv:.1f}%{dv_str}")
        if fam is not None or fec is not None:
            parts = []
            if fam is not None:
                parts.append(f"FAMACHA {fam}")
            if fec is not None:
                parts.append(f"FEC {fec} EPG")
            factors.append(", ".join(parts))
        if short_days > 0:
            factors.append(f"{short_days:.1f} d on grass < {rm['h_ref']} cm in {'/'.join(pads_visited) or 'pasture'}")
        elif alb is not None or hb is not None:
            factors.append(f"Alb {alb or '-'} g/L, Hb {hb or '-'} g/L")

        top_3 = factors[:3]
        if target_set is None or s["sample_id"] in target_set:
            scored_results.append({
                "sample_id": s["sample_id"],
                "eid": eid,
                "sampled_at": s["sampled_at"],
                "pcv_pct": pcv,
                "famacha": fam,
                "fec_epg": fec,
                "category": cat,
                "points": pts,
                "top_factors": top_3,
                "exp_max_14_42": exp_max,
            })

    with conn.cursor() as cur:
        cur.executemany(
            """
            UPDATE blood_sample
            SET category = %s, points = %s, top_factors = %s::jsonb
            WHERE sample_id = %s
            """,
            [(r["category"], r["points"], json.dumps(r["top_factors"]), r["sample_id"]) for r in scored_results],
        )

    return scored_results


def generate_decisions(conn, ref_date: date | None = None) -> list[dict]:
    """Spec 5.1, 5.2, 5.3: Evaluate group move and per-sheep decisions on ref_date."""
    cfg = get_system_settings(conn)
    rm = cfg["risk_model"]
    dr = cfg["decision_rules"]
    sc = cfg["sheep_scoring"]

    with conn.cursor() as cur:
        if ref_date is None:
            cur.execute("SELECT MAX(date) AS max_d FROM cell_day")
            row = cur.fetchone()
            if not row or not row["max_d"]:
                return []
            ref_date = row["max_d"]

        # Find active paddock for G1 on ref_date (or latest grazing_log)
        cur.execute(
            """
            SELECT paddock_id, head_count
            FROM grazing_log
            WHERE group_id = 'G1' AND lower(period)::date <= %s
            ORDER BY lower(period) DESC
            LIMIT 1
            """,
            (ref_date,),
        )
        gl = cur.fetchone()
        active_pad = gl["paddock_id"] if gl else "P03"

        # Aggregate cell_day per paddock on ref_date
        cur.execute(
            """
            SELECT
                paddock_id,
                PERCENTILE_CONT(0.8) WITHIN GROUP (ORDER BY risk_score) AS risk_p80,
                PERCENTILE_CONT(0.8) WITHIN GROUP (ORDER BY risk_7d_score) AS risk_7d_p80,
                AVG(CASE WHEN risk_class = 'high' THEN 1.0 ELSE 0.0 END) AS share_high,
                PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY h_med_cm) AS h_med,
                MAX(days_since_grazed) AS rest_days,
                MAX(gdd_7_28) AS gdd_7_28
            FROM cell_day
            WHERE date = %s AND paddock_id IS NOT NULL
            GROUP BY paddock_id
            ORDER BY paddock_id
            """,
            (ref_date,),
        )
        pad_stats = {r["paddock_id"]: r for r in cur.fetchall()}

        # Latest blood sample per active sheep
        cur.execute(
            """
            SELECT DISTINCT ON (b.eid)
                b.sample_id, b.eid, a.visual_id, a.group_id,
                b.sampled_at, b.pcv_pct, b.famacha, b.fec_epg, b.category, b.points, b.top_factors
            FROM blood_sample b
            JOIN animal a ON a.eid = b.eid
            WHERE b.sampled_at::date <= %s AND a.status != 'dead'
            ORDER BY b.eid, b.sampled_at DESC
            """,
            (ref_date,),
        )
        latest_sheep = cur.fetchall()

    created_decisions = []
    cur_pad = pad_stats.get(active_pad)

    # ---- Decision 1: Group Move (Spec 5.2) ----
    if cur_pad:
        bad_sheep = [s for s in latest_sheep if s["category"] in ("action", "critical")]
        frac_bad = len(bad_sheep) / max(1, len(latest_sheep))
        reasons = []
        if float(cur_pad["share_high"]) >= float(dr["share_high_threshold"]):
            reasons.append({"factor": "share_high_risk_area", "value": round(float(cur_pad["share_high"]), 2), "threshold": float(dr["share_high_threshold"])})
        if float(cur_pad["h_med"]) < float(rm["h_ref"]):
            reasons.append({"factor": "median_grass_height_cm", "value": round(float(cur_pad["h_med"]), 2), "threshold": float(rm["h_ref"])})
        if frac_bad >= float(dr["sheep_bad_threshold"]):
            reasons.append({"factor": "share_sheep_action_critical", "value": round(frac_bad, 2), "threshold": float(dr["sheep_bad_threshold"])})
        if cur_pad["gdd_7_28"] is not None:
            reasons.append({"factor": "gdd_7_28", "value": round(float(cur_pad["gdd_7_28"]), 1)})

        urgency = None
        if any(r["factor"] != "gdd_7_28" for r in reasons):
            urgency = "now"
        elif float(cur_pad["risk_7d_p80"] or 0.0) >= float(rm["risk_high"]):
            urgency = "plan_3d"
            reasons.append({"factor": "forecast_7d_risk_p80", "value": round(float(cur_pad["risk_7d_p80"]), 2), "threshold": float(rm["risk_high"])})

        if urgency:
            # Target paddock selection
            eligible = []
            fallback = None
            for pid, ps in pad_stats.items():
                if pid in (active_pad, "P05"):
                    continue
                if fallback is None or float(ps["h_med"]) > float(fallback["h_med"]):
                    fallback = ps
                if float(ps["h_med"]) >= float(dr["target_min_grass_cm"]) and int(ps["rest_days"] or 0) >= int(dr["min_rest_days"]):
                    eligible.append(ps)
            eligible.sort(key=lambda x: float(x["risk_p80"]))
            target = eligible[0] if eligible else fallback
            to_pad = target["paddock_id"] if target else "SUPPLEMENTAL_FEED"

            # Build exclude_zones_geojson for high-risk cells inside active paddock
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT jsonb_build_object(
                        'type', 'FeatureCollection',
                        'features', COALESCE(jsonb_agg(
                            jsonb_build_object(
                                'type', 'Feature',
                                'properties', jsonb_build_object('cell_id', cd.cell_id, 'zone_type', cd.zone_type, 'risk_score', cd.risk_score),
                                'geometry', ST_AsGeoJSON(gc.geom)::jsonb
                            )
                        ), '[]'::jsonb)
                    ) AS fc
                    FROM cell_day cd
                    JOIN grid_cell gc ON gc.cell_id = cd.cell_id
                    WHERE cd.date = %s AND cd.paddock_id = %s AND cd.risk_class = 'high'
                    """,
                    (ref_date, active_pad),
                )
                excl_fc = cur.fetchone()["fc"]

            dec_id = f"DEC-{ref_date.isoformat()}-MOVE-{active_pad}"
            excl_uri = upload_json(excl_fc, f"PA1/decisions/{dec_id}_exclude.geojson")
            payload = {
                "decision_id": dec_id,
                "type": "MOVE_GROUP",
                "created_utc": datetime.combine(ref_date, datetime.min.time(), tzinfo=timezone.utc).replace(hour=4).isoformat(),
                "group_id": "G1",
                "from_paddock": active_pad,
                "to_paddock": to_pad,
                "urgency": urgency,
                "reasons": reasons,
                "target_checks": {
                    "risk_p80": round(float(target["risk_p80"]), 2) if target else None,
                    "grass_height_cm": round(float(target["h_med"]), 1) if target else None,
                    "rest_days": int(target["rest_days"] or 0) if target else None,
                    "water": True,
                    "eligible_paddock_found": bool(eligible),
                },
                "exclude_zones_geojson": excl_uri,
                "model_versions": {"paddock_risk": rm.get("model_version", "pr-1.3.0")},
                "mode": dr.get("mode", "recommendation"),
                "status": "pending_confirmation",
            }
            notif = (
                f"MOVE GROUP G1 ({urgency.upper()}): Move from {active_pad} to {to_pad}. "
                f"High-risk area {float(cur_pad['share_high'])*100:.0f}%, median grass {float(cur_pad['h_med']):.1f} cm. "
                f"[Confirm] [Reject with reason]"
            )
            created_decisions.append({
                "decision_id": dec_id,
                "type": "MOVE_GROUP",
                "created_utc": payload["created_utc"],
                "group_id": "G1",
                "eid": None,
                "visual_id": None,
                "from_paddock": active_pad,
                "to_paddock": to_pad,
                "urgency": urgency,
                "category": None,
                "vet_within_hours": None,
                "payload_json": payload,
                "notification_text": notif,
                "mode": payload["mode"],
                "status": "open",
                "model_versions": payload["model_versions"],
            })

    # ---- Decision 2: Per-sheep Matrix (Spec 5.1) ----
    p_risk_p80 = float(cur_pad["risk_p80"]) if cur_pad else 0.5
    p_risk_cls = "high" if p_risk_p80 >= float(rm["risk_high"]) else ("medium" if p_risk_p80 >= float(rm["risk_low"]) else "low")

    for s in latest_sheep:
        cat = s["category"]
        if cat in ("action", "critical"):
            vet_h = 24 if cat == "critical" else (72 if p_risk_cls == "low" else 48)
            dec_id = f"DEC-{s['sampled_at'].date().isoformat()}-{s['visual_id']}"
            prob_clin = 0.91 if cat == "critical" else 0.72
            payload = {
                "decision_id": dec_id,
                "type": "REMOVE_FROM_FLOCK",
                "created_utc": datetime.now(timezone.utc).isoformat(),
                "eid": s["eid"],
                "visual_id": s["visual_id"],
                "group_id": s["group_id"],
                "category": cat,
                "probability_clinical": prob_clin,
                "vet_within_hours": vet_h,
                "top_factors": s["top_factors"] or [],
                "source_sample": s["sample_id"],
                "suggested_location": "P05 (hospital paddock)",
                "model_versions": {"sheep_health": sc.get("model_version", "rules-1.1.0")},
                "status": "open",
            }
            notif = (
                f"{'URGENT' if cat == 'critical' else 'ACTION'}: sheep {s['visual_id']} (group {s['group_id']}) — "
                f"risk of clinical parasitism. PCV {s['pcv_pct']}%, FAMACHA {s['famacha'] or '-'}. "
                f"Move it out of the flock to P05 (hospital) and call the vet within {vet_h} h. [Confirm] [Reject with reason]"
            )
            created_decisions.append({
                "decision_id": dec_id,
                "type": "REMOVE_FROM_FLOCK",
                "created_utc": payload["created_utc"],
                "group_id": s["group_id"],
                "eid": s["eid"],
                "visual_id": s["visual_id"],
                "from_paddock": active_pad,
                "to_paddock": "P05",
                "urgency": "urgent" if cat == "critical" else "action",
                "category": cat,
                "vet_within_hours": vet_h,
                "payload_json": payload,
                "notification_text": notif,
                "mode": "recommendation",
                "status": "open",
                "model_versions": payload["model_versions"],
            })
        elif cat == "watch" and p_risk_cls == "high":
            dec_id = f"DEC-{s['sampled_at'].date().isoformat()}-INSP-{s['visual_id']}"
            payload = {
                "decision_id": dec_id,
                "type": "INSPECT_SHEEP",
                "created_utc": datetime.now(timezone.utc).isoformat(),
                "eid": s["eid"],
                "visual_id": s["visual_id"],
                "group_id": s["group_id"],
                "category": cat,
                "vet_within_hours": 72,
                "top_factors": s["top_factors"] or [],
                "source_sample": s["sample_id"],
                "paddock_risk": p_risk_cls,
                "model_versions": {"sheep_health": sc.get("model_version", "rules-1.1.0")},
                "status": "open",
            }
            notif = f"WATCH IN HIGH-RISK PADDOCK: Inspect sheep {s['visual_id']} (FAMACHA check) within 3 days."
            created_decisions.append({
                "decision_id": dec_id,
                "type": "INSPECT_SHEEP",
                "created_utc": payload["created_utc"],
                "group_id": s["group_id"],
                "eid": s["eid"],
                "visual_id": s["visual_id"],
                "from_paddock": active_pad,
                "to_paddock": None,
                "urgency": "watch",
                "category": cat,
                "vet_within_hours": 72,
                "payload_json": payload,
                "notification_text": notif,
                "mode": "recommendation",
                "status": "open",
                "model_versions": payload["model_versions"],
            })

    with conn.cursor() as cur:
        for d in created_decisions:
            cur.execute(
                """
                INSERT INTO decision (
                    decision_id, type, created_utc, group_id, eid, visual_id,
                    from_paddock, to_paddock, urgency, category, vet_within_hours,
                    payload_json, notification_text, mode, status, model_versions
                ) VALUES (
                    %s, %s, %s, %s, %s, %s,
                    %s, %s, %s, %s, %s,
                    %s::jsonb, %s, %s, %s, %s::jsonb
                )
                ON CONFLICT (decision_id) DO NOTHING
                """,
                (
                    d["decision_id"], d["type"], d["created_utc"], d["group_id"], d["eid"], d["visual_id"],
                    d["from_paddock"], d["to_paddock"], d["urgency"], d["category"], d["vet_within_hours"],
                    json.dumps(d["payload_json"]), d["notification_text"], d["mode"], d["status"],
                    json.dumps(d["model_versions"]),
                ),
            )
    return created_decisions


def run_hypothesis_test(conn) -> dict:
    """
    Spec 4.3: OLS regression on consecutive blood sample pairs:
      delta_PCV = b0 + beta_h * ShortGrassDays + b_w * (GDD/100) + b_k * MeanExposure
    """
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT sample_id, eid, sampled_at::date AS sdate, pcv_pct
            FROM blood_sample
            WHERE pcv_pct IS NOT NULL
            ORDER BY eid, sampled_at
            """
        )
        samples = cur.fetchall()
        cur.execute("SELECT eid, date, exposure_mean, short_grass_day FROM animal_day")
        ad_rows = cur.fetchall()
        cur.execute("SELECT date, gdd FROM weather_daily")
        w_rows = cur.fetchall()

    w_gdd = {r["date"]: float(r["gdd"] or 0.0) for r in w_rows}
    ad_map: dict[tuple[str, date], dict] = {(r["eid"], r["date"]): r for r in ad_rows}

    by_eid: dict[str, list[dict]] = {}
    for s in samples:
        by_eid.setdefault(s["eid"], []).append(s)

    X_rows = []
    y_vals = []
    scatter_points = []
    for eid, lst in by_eid.items():
        for i in range(len(lst) - 1):
            a, b = lst[i], lst[i + 1]
            sdate = b["sdate"]
            short_days = 0.0
            gdd_sum = 0.0
            exp_sum = 0.0
            for offset in range(14, 43):
                d = sdate - timedelta(days=offset)
                gdd_sum += w_gdd.get(d, 0.0)
                ad = ad_map.get((eid, d))
                if ad:
                    short_days += float(ad["short_grass_day"] or 0.0)
                    exp_sum += float(ad["exposure_mean"] or 0.0)
            d_pcv = float(b["pcv_pct"]) - float(a["pcv_pct"])
            X_rows.append([1.0, short_days, gdd_sum / 100.0, exp_sum])
            y_vals.append(d_pcv)
            scatter_points.append({
                "eid": eid,
                "short_grass_days": round(short_days, 2),
                "delta_pcv": round(d_pcv, 2),
                "gdd": round(gdd_sum, 1),
                "exposure": round(exp_sum, 2),
            })

    n = len(X_rows)
    if n < 8:
        return {
            "n_pairs": n,
            "beta_h": None,
            "se_h": None,
            "ci_95": None,
            "p_value": None,
            "verdict": "insufficient_data",
            "message": "Not enough paired blood samples (minimum 8 pairs required).",
            "points": scatter_points,
            "linear_fit": None,
        }

    X = np.array(X_rows, dtype=float)
    y = np.array(y_vals, dtype=float)
    # Use tiny ridge fallback if X'X is nearly singular due to small sample size
    XtX = X.T @ X
    if np.linalg.cond(XtX) > 1e8:
        XtX = XtX + np.eye(X.shape[1]) * 1e-4
    inv = np.linalg.inv(XtX)
    beta = inv @ (X.T @ y)
    resid = y - X @ beta
    dof = max(1, n - X.shape[1])
    s2 = float((resid @ resid) / dof)
    se = np.sqrt(np.maximum(np.diag(inv) * s2, 1e-12))

    # Bivariate linear fit (ShortGrassDays vs delta_PCV) for chart trendline
    x_s = X[:, 1]
    if float(np.std(x_s)) > 1e-6:
        slope, intercept = np.polyfit(x_s, y, 1)
        linear_fit = {"slope": round(float(slope), 4), "intercept": round(float(intercept), 4)}
    else:
        linear_fit = {"slope": 0.0, "intercept": round(float(np.mean(y)), 4)}

    beta_h = float(beta[1])
    se_h = float(se[1])
    t_crit = float(stats.t.ppf(0.975, df=dof))
    ci_lo = beta_h - t_crit * se_h
    ci_hi = beta_h + t_crit * se_h
    t_stat = beta_h / se_h if se_h > 0 else 0.0
    p_val = float(2.0 * (1.0 - stats.t.cdf(abs(t_stat), df=dof)))

    if ci_hi < 0:
        verdict = "supported"
        msg = "Hypothesis supported: days on short grass significantly reduce PCV (95% CI < 0). Keep/update w_h from data."
    elif ci_lo > 0:
        verdict = "not_supported_opposite"
        msg = "Estimate is positive — short-grass effect not confirmed; reduce w_h weight and rely on weather/contamination."
    else:
        verdict = "not_significant"
        msg = "Effect not statistically significant (95% CI includes 0) — system lowers grass-height weight."

    return {
        "n_pairs": n,
        "beta_h": round(beta_h, 4),
        "se_h": round(se_h, 4),
        "ci_95": [round(ci_lo, 4), round(ci_hi, 4)],
        "p_value": round(p_val, 4),
        "verdict": verdict,
        "message": msg,
        "points": scatter_points,
        "linear_fit": linear_fit,
    }
