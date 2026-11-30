from datetime import datetime
from typing import Any


def _parse_float(val: Any) -> float | None:
    if val is None or str(val).strip() == "":
        return None
    return float(val)


def _parse_int(val: Any) -> int | None:
    if val is None or str(val).strip() == "":
        return None
    return int(float(val))


def _parse_dt(val: Any) -> datetime | None:
    if val is None or str(val).strip() == "":
        return None
    s = str(val).strip().replace("Z", "+00:00")
    return datetime.fromisoformat(s)


def validate_blood_rows(rows: list[dict], known_eids: set[str]) -> tuple[list[dict], list[dict]]:
    """Validate D4/D7 blood samples per Specification Section 6.1. Never silently drops errors."""
    accepted = []
    errors = []
    for idx, raw in enumerate(rows, start=1):
        row_errors = []
        sample_id = (raw.get("sample_id") or "").strip()
        eid = (raw.get("eid") or "").strip()
        if not sample_id:
            row_errors.append({"row": idx, "field": "sample_id", "message": "Missing sample_id"})
        if not eid or eid not in known_eids:
            row_errors.append({"row": idx, "field": "eid", "message": f"Unknown or missing eid '{eid}'"})

        try:
            sampled_at = _parse_dt(raw.get("sampled_utc") or raw.get("sampled_at"))
            if not sampled_at:
                row_errors.append({"row": idx, "field": "sampled_utc", "message": "Missing sampled_utc"})
        except ValueError:
            sampled_at = None
            row_errors.append({"row": idx, "field": "sampled_utc", "message": "Invalid ISO-8601 timestamp"})

        try:
            reported_at = _parse_dt(raw.get("reported_utc") or raw.get("reported_at"))
        except ValueError:
            reported_at = None
            row_errors.append({"row": idx, "field": "reported_utc", "message": "Invalid ISO-8601 timestamp"})

        if sampled_at and reported_at and sampled_at > reported_at:
            row_errors.append({"row": idx, "field": "sampled_utc", "message": "sampled_utc cannot be after reported_utc"})

        numeric_ranges = [
            ("pcv_pct", 5.0, 60.0, False),
            ("hb_g_l", 20.0, 200.0, True),
            ("rbc_10e12_l", 1.0, 20.0, True),
            ("wbc_10e9_l", 0.5, 40.0, True),
            ("eos_pct", 0.0, 60.0, True),
            ("tp_g_l", 20.0, 120.0, True),
            ("alb_g_l", 5.0, 60.0, True),
            ("pepsinogen_u", 0.0, 5000.0, True),
            ("bcs", 1.0, 5.0, True),
            ("weight_kg", 5.0, 150.0, True),
        ]
        parsed_nums = {}
        for field, lo, hi, optional in numeric_ranges:
            try:
                val = _parse_float(raw.get(field))
            except ValueError:
                row_errors.append({"row": idx, "field": field, "message": f"Non-numeric value '{raw.get(field)}'"})
                continue
            if val is None:
                if not optional:
                    row_errors.append({"row": idx, "field": field, "message": f"Missing required {field}"})
            elif not (lo <= val <= hi):
                row_errors.append({"row": idx, "field": field, "message": f"{field}={val} out of valid range [{lo}, {hi}]"})
            parsed_nums[field] = val

        for int_field, lo, hi in [("famacha", 1, 5), ("fec_epg", 0, 50000)]:
            try:
                ival = _parse_int(raw.get(int_field))
            except ValueError:
                row_errors.append({"row": idx, "field": int_field, "message": f"Non-integer value '{raw.get(int_field)}'"})
                continue
            if ival is not None and not (lo <= ival <= hi):
                row_errors.append({"row": idx, "field": int_field, "message": f"{int_field}={ival} out of range [{lo}, {hi}]"})
            parsed_nums[int_field] = ival

        if row_errors:
            errors.extend(row_errors)
            continue

        accepted.append({
            "sample_id": sample_id,
            "eid": eid,
            "sampled_at": sampled_at,
            "reported_at": reported_at or sampled_at,
            "lab_id": (raw.get("lab_id") or "LAB-01").strip(),
            "comment": (raw.get("comment") or "").strip(),
            **parsed_nums,
        })
    return accepted, errors


def validate_grass_rows(rows: list[dict]) -> tuple[list[dict], list[dict]]:
    accepted = []
    errors = []
    for idx, raw in enumerate(rows, start=1):
        row_errors = []
        measure_id = (raw.get("measure_id") or f"GH-WEB-{idx:05d}").strip()
        try:
            date_utc = _parse_dt(raw.get("date_utc"))
            if not date_utc:
                row_errors.append({"row": idx, "field": "date_utc", "message": "Missing date_utc"})
        except ValueError:
            date_utc = None
            row_errors.append({"row": idx, "field": "date_utc", "message": "Invalid timestamp"})

        try:
            lat = float(raw.get("lat"))
            lon = float(raw.get("lon"))
            if not (-90 <= lat <= 90 and -180 <= lon <= 180):
                row_errors.append({"row": idx, "field": "lat/lon", "message": "Coordinates out of WGS84 bounds"})
        except (TypeError, ValueError):
            lat = lon = None
            row_errors.append({"row": idx, "field": "lat/lon", "message": "Invalid lat/lon"})

        try:
            height_cm = float(raw.get("height_cm"))
            if not (0.0 <= height_cm <= 100.0):
                row_errors.append({"row": idx, "field": "height_cm", "message": f"height_cm={height_cm} out of [0, 100]"})
        except (TypeError, ValueError):
            height_cm = None
            row_errors.append({"row": idx, "field": "height_cm", "message": "Invalid height_cm"})

        if row_errors:
            errors.extend(row_errors)
            continue

        accepted.append({
            "measure_id": measure_id,
            "date_utc": date_utc,
            "pasture_id": (raw.get("pasture_id") or "PA1").strip(),
            "paddock_id": (raw.get("paddock_id") or "").strip() or None,
            "lat": lat,
            "lon": lon,
            "height_cm": height_cm,
            "method": (raw.get("method") or "sward_stick").strip(),
            "operator": (raw.get("operator") or "op01").strip(),
            "note": (raw.get("note") or "").strip(),
        })
    return accepted, errors


def validate_grazing_rows(rows: list[dict], known_paddocks: set[str]) -> tuple[list[dict], list[dict]]:
    accepted = []
    errors = []
    for idx, raw in enumerate(rows, start=1):
        row_errors = []
        grazing_id = (raw.get("grazing_id") or "").strip()
        paddock_id = (raw.get("paddock_id") or "").strip()
        if not grazing_id:
            row_errors.append({"row": idx, "field": "grazing_id", "message": "Missing grazing_id"})
        if paddock_id not in known_paddocks:
            row_errors.append({"row": idx, "field": "paddock_id", "message": f"Unknown paddock_id '{paddock_id}'"})
        try:
            in_utc = _parse_dt(raw.get("in_utc"))
            out_utc = _parse_dt(raw.get("out_utc"))
            if not in_utc or not out_utc or in_utc >= out_utc:
                row_errors.append({"row": idx, "field": "in_utc/out_utc", "message": "in_utc must be strictly before out_utc"})
        except ValueError:
            in_utc = out_utc = None
            row_errors.append({"row": idx, "field": "in_utc/out_utc", "message": "Invalid ISO timestamps"})

        try:
            head_count = int(raw.get("head_count"))
            if head_count <= 0:
                row_errors.append({"row": idx, "field": "head_count", "message": "head_count must be > 0"})
        except (TypeError, ValueError):
            head_count = None
            row_errors.append({"row": idx, "field": "head_count", "message": "Invalid head_count"})

        if row_errors:
            errors.extend(row_errors)
            continue

        accepted.append({
            "grazing_id": grazing_id,
            "group_id": (raw.get("group_id") or "G1").strip(),
            "pasture_id": (raw.get("pasture_id") or "PA1").strip(),
            "paddock_id": paddock_id,
            "in_utc": in_utc,
            "out_utc": out_utc,
            "head_count": head_count,
            "entry_height_cm": _parse_float(raw.get("entry_height_cm")),
            "exit_height_cm": _parse_float(raw.get("exit_height_cm")),
        })
    return accepted, errors
