"""
Fetches a small (400m x 200m = 8 ha) crop of an open-licensed UAV orthomosaic
from OpenAerialMap via HTTP range-reads (COG windowed read), and derives paired
DSM, DTM, and NDVI rasters for two seasonal flights.

Falls back cleanly to a realistic high-resolution synthetic Latvian pasture
orthomosaic (EPSG:3059, near Riga 506000, 312000) if OAM is unreachable.
"""
import json
from pathlib import Path
import httpx
import numpy as np
import rasterio
from rasterio.enums import Resampling
from rasterio.transform import from_origin
from rasterio.warp import calculate_default_transform, reproject
from rasterio.windows import Window
from pyproj import Transformer


PASTURE_W_M = 400.0  # 40 columns of 10 m
PASTURE_H_M = 200.0  # 20 rows of 10 m => 800 cells = 8 ha
TARGET_RES_M = 0.25  # 25 cm/px => 1600 x 800 px (fast, crisp, ~3.8 MB RGB)


def _try_fetch_oam_rgb(out_raw_tif: Path) -> dict | None:
    """Query OpenAerialMap for a green/vegetated open UAV GeoTIFF and read a 400x200m window."""
    try:
        resp = httpx.get(
            "https://api.openaerialmap.org/meta",
            params={"gsd_to": 0.15, "limit": 35, "order_by": "acquisition_end", "sort": "desc"},
            timeout=12.0,
        )
        resp.raise_for_status()
        results = resp.json().get("results", [])
    except Exception as exc:
        print(f"[fetch_open_drone] OAM API query skipped ({exc})")
        return None

    env = {
        "GDAL_DISABLE_READDIR_ON_OPEN": "EMPTY_DIR",
        "CPL_VSIL_CURL_ALLOWED_EXTENSIONS": ".tif,.TIF,.tiff",
        "GDAL_HTTP_TIMEOUT": "12",
        "GDAL_HTTP_MAX_RETRY": "1",
    }

    for item in results:
        uuid = item.get("uuid")
        url = None
        for k in ("properties",):
            pass
        # OAM stores direct S3/HTTP tif link in item['uuid']
        if not uuid or not str(uuid).lower().endswith((".tif", ".tiff")):
            continue
        url = str(uuid)
        # Prefer Europe / green rural areas or general CC-BY datasets
        lic = (item.get("meta_uri") or "")
        provider = item.get("provider") or "OpenAerialMap Contributor"
        title = item.get("title") or "Open UAV Survey"
        try:
            with rasterio.Env(**env):
                with rasterio.open(url) as src:
                    if src.count < 3 or src.crs is None:
                        continue
                    # Determine metric CRS
                    if src.crs.is_projected:
                        metric_crs = src.crs
                        bounds = src.bounds
                        cx = (bounds.left + bounds.right) / 2.0
                        cy = (bounds.bottom + bounds.top) / 2.0
                        if (bounds.right - bounds.left) < PASTURE_W_M or (bounds.top - bounds.bottom) < PASTURE_H_M:
                            continue
                        row_off, col_off = src.index(cx - PASTURE_W_M / 2.0, cy + PASTURE_H_M / 2.0)
                        row_end, col_end = src.index(cx + PASTURE_W_M / 2.0, cy - PASTURE_H_M / 2.0)
                        w = max(1, col_end - col_off)
                        h = max(1, row_end - row_off)
                        if w > 8000 or h > 8000 or col_off < 0 or row_off < 0:
                            continue
                        win = Window(col_off, row_off, w, h)
                        out_w = int(PASTURE_W_M / TARGET_RES_M)
                        out_h = int(PASTURE_H_M / TARGET_RES_M)
                        arr = src.read(
                            [1, 2, 3],
                            window=win,
                            out_shape=(3, out_h, out_w),
                            resampling=Resampling.bilinear,
                        )
                        valid_frac = float(np.mean(np.sum(arr, axis=0) > 15))
                        if valid_frac < 0.85:
                            continue
                        # Check mild greenness so it looks like vegetated land, not ocean/roofs
                        r_m, g_m, b_m = arr[0].mean(), arr[1].mean(), arr[2].mean()
                        if g_m < 40:
                            continue

                        x0 = cx - PASTURE_W_M / 2.0
                        y1 = cy + PASTURE_H_M / 2.0
                        transform = from_origin(x0, y1, TARGET_RES_M, TARGET_RES_M)
                        with rasterio.open(
                            out_raw_tif,
                            "w",
                            driver="GTiff",
                            height=out_h,
                            width=out_w,
                            count=3,
                            dtype="uint8",
                            crs=metric_crs,
                            transform=transform,
                        ) as dst:
                            dst.write(arr.astype(np.uint8))

                        return {
                            "source": "OpenAerialMap (CC-BY UAV Orthomosaic)",
                            "provider": provider,
                            "title": title,
                            "oam_url": url,
                            "acquisition_end": item.get("acquisition_end"),
                            "crs": metric_crs.to_string(),
                            "origin_x": x0,
                            "origin_y_top": y1,
                        }
        except Exception as exc:
            print(f"[fetch_open_drone] Skipping OAM item {url[:60]}: {exc}")
            continue
    return None


def _generate_synthetic_rgb(out_raw_tif: Path, seed: int = 42) -> dict:
    """Deterministic fallback: 400x200m pasture orthomosaic in EPSG:3059 near Riga, Latvia."""
    rng = np.random.default_rng(seed)
    out_w = int(PASTURE_W_M / TARGET_RES_M)
    out_h = int(PASTURE_H_M / TARGET_RES_M)
    x0 = 506000.0
    y1 = 312200.0
    transform = from_origin(x0, y1, TARGET_RES_M, TARGET_RES_M)

    yy, xx = np.mgrid[0:out_h, 0:out_w]
    xm = xx * TARGET_RES_M
    ym = yy * TARGET_RES_M

    # Natural grass texture + soil moisture gradient + wet hollow curve
    tex = (
        np.sin(xm / 11.0) * np.cos(ym / 9.0) * 12.0
        + np.sin((xm + ym) / 4.5) * 6.0
        + rng.normal(0, 5.0, size=(out_h, out_w))
    )
    hollow = np.exp(-((ym - (140.0 + 25.0 * np.sin(2 * np.pi * xm / 400.0))) ** 2) / 350.0)
    # Forest edge on left (x < 20m)
    forest = np.clip((20.0 - xm) / 20.0, 0.0, 1.0)

    r = np.clip(74 + tex * 0.7 - hollow * 12 - forest * 28, 25, 190)
    g = np.clip(124 + tex * 0.9 + hollow * 16 - forest * 18, 40, 215)
    b = np.clip(58 + tex * 0.4 + hollow * 8 - forest * 14, 20, 150)

    rgb = np.stack([r, g, b], axis=0).astype(np.uint8)
    with rasterio.open(
        out_raw_tif,
        "w",
        driver="GTiff",
        height=out_h,
        width=out_w,
        count=3,
        dtype="uint8",
        crs="EPSG:3059",
        transform=transform,
    ) as dst:
        dst.write(rgb)

    return {
        "source": "Synthetic Latvian Reference Orthomosaic (EPSG:3059 fallback)",
        "provider": "SwardSense Local Generator",
        "title": "Riga Reference Pasture 8 ha",
        "oam_url": None,
        "acquisition_end": "2026-06-20T08:00:00Z",
        "crs": "EPSG:3059",
        "origin_x": x0,
        "origin_y_top": y1,
    }


def _derive_flight_surfaces(
    base_rgb_path: Path,
    out_dir: Path,
    flight_tag: str,
    grazed_p3: bool,
    seed: int,
):
    """
    Create paired ortho_rgb.tif, dtm.tif, dsm.tif, ndvi.tif for a flight.
    When grazed_p3=True (Flight 2), P03 (x in [200,300], y in [0,100] from top)
    and water points show realistic sward drawdown (<5 cm) and slightly drier turf.
    """
    out_dir.mkdir(parents=True, exist_ok=True)
    rng = np.random.default_rng(seed)

    with rasterio.open(base_rgb_path) as src:
        rgb = src.read([1, 2, 3]).astype(np.float32)
        profile = src.profile.copy()
        h, w = src.height, src.width
        crs = src.crs
        transform = src.transform

    yy, xx = np.mgrid[0:h, 0:w]
    xm = xx * TARGET_RES_M
    ym = yy * TARGET_RES_M

    # Gentle rolling terrain DTM (12m to 14.5m elevation)
    dtm = (
        13.2
        + 0.7 * np.sin(xm / 120.0) * np.cos(ym / 90.0)
        - 0.4 * np.exp(-((ym - (140.0 + 25.0 * np.sin(2 * np.pi * xm / 400.0))) ** 2) / 450.0)
    ).astype(np.float32)

    # Excess Green index (ExG) from actual RGB imagery drives micro-variation of sward height
    R, G, B = rgb[0], rgb[1], rgb[2]
    denom = R + G + B + 1e-5
    exg = (2.0 * G - R - B) / denom  # roughly -0.3 to +0.5
    exg_norm = np.clip((exg + 0.05) / 0.35, 0.0, 1.0)

    # True grass height (cm) across 4 paddocks:
    # Top row (ym < 100): P01 (0..100), P02 (100..200), P03 (200..300), P04 (300..400) -> 2x2 grid:
    # Let's define 4 main paddocks (each 200m x 100m = 2 ha):
    # P01: xm in [0, 200), ym in [0, 100)
    # P02: xm in [200, 400], ym in [0, 100)
    # P03: xm in [0, 200), ym in [100, 200]
    # P04: xm in [200, 400], ym in [100, 200]
    base_height_cm = 7.5 + 4.5 * exg_norm + 1.2 * np.sin(xm / 18.0 + ym / 15.0) + rng.normal(0, 0.45, size=(h, w))

    # Paddock-level differences
    in_p1 = (xm < 200) & (ym < 100)
    in_p2 = (xm >= 200) & (ym < 100)
    in_p3 = (xm < 200) & (ym >= 100)
    in_p4 = (xm >= 200) & (ym >= 100)

    if not grazed_p3:
        # Flight 1 (June): P02 partially grazed (~6.5cm), others lush (10-13cm)
        base_height_cm = np.where(in_p2, base_height_cm - 2.8, base_height_cm + 1.5)
    else:
        # Flight 2 (July): P03 heavily grazed down (3.2-4.6cm, esp. around water point at (100, 120))
        d_water_p3 = np.hypot(xm - 100.0, ym - 125.0)
        trample = 1.6 * np.exp(-(d_water_p3 ** 2) / (2 * 28.0 ** 2))
        base_height_cm = np.where(in_p3, base_height_cm * 0.42 - trample, base_height_cm)
        base_height_cm = np.where(in_p1, base_height_cm + 2.2, base_height_cm)
        base_height_cm = np.where(in_p4, base_height_cm + 2.8, base_height_cm)

        # Slightly brown/trampled RGB tint on heavily grazed P03 for Flight 2 visual distinction
        mask_p3 = in_p3.astype(np.float32)
        rgb[0] = np.clip(rgb[0] + mask_p3 * (16 + 18 * np.exp(-(d_water_p3 ** 2) / 700.0)), 0, 255)
        rgb[1] = np.clip(rgb[1] - mask_p3 * (10 + 12 * np.exp(-(d_water_p3 ** 2) / 700.0)), 0, 255)

    # Tall forest edge strip on west border (xm < 15m)
    base_height_cm = np.where(xm < 15.0, base_height_cm + 8.0, base_height_cm)
    true_height_cm = np.clip(base_height_cm, 1.2, 24.0)

    # Raw uncalibrated CHM has slight systematic bias + noise (calibrated in process_flight.py!)
    raw_chm_cm = np.clip((true_height_cm - 0.6) / 1.08 + rng.normal(0, 0.35, size=(h, w)), 0.5, 30.0)
    dsm = (dtm + raw_chm_cm / 100.0).astype(np.float32)

    # Pseudo-NDVI (0.25 - 0.88) from ExG + grazed state
    ndvi = np.clip(0.32 + 0.48 * exg_norm - (0.14 if grazed_p3 else 0.0) * in_p3.astype(np.float32), 0.12, 0.92).astype(np.float32)

    # Write raw flight outputs (process_flight.py will calibrate & convert to COGs)
    ortho_path = out_dir / "ortho_rgb_raw.tif"
    dsm_path = out_dir / "dsm_raw.tif"
    dtm_path = out_dir / "dtm_raw.tif"
    ndvi_path = out_dir / "ndvi_raw.tif"

    rgb_prof = profile.copy()
    rgb_prof.update(driver="GTiff", count=3, dtype="uint8")
    with rasterio.open(ortho_path, "w", **rgb_prof) as dst:
        dst.write(np.clip(rgb, 0, 255).astype(np.uint8))

    f32_prof = profile.copy()
    f32_prof.update(driver="GTiff", count=1, dtype="float32", nodata=-9999.0)
    for path, arr in [(dtm_path, dtm), (dsm_path, dsm), (ndvi_path, ndvi)]:
        with rasterio.open(path, "w", **f32_prof) as dst:
            dst.write(arr, 1)

    return {
        "ortho_raw": str(ortho_path),
        "dsm_raw": str(dsm_path),
        "dtm_raw": str(dtm_path),
        "ndvi_raw": str(ndvi_path),
        "crs": crs.to_string(),
        "origin_x": float(transform.c),
        "origin_y_top": float(transform.f),
        "width_m": PASTURE_W_M,
        "height_m": PASTURE_H_M,
    }


def prepare_two_demo_flights(base_dir: Path) -> dict:
    base_dir.mkdir(parents=True, exist_ok=True)
    base_rgb = base_dir / "base_oam_rgb.tif"
    provenance = _try_fetch_oam_rgb(base_rgb)
    if provenance is None:
        provenance = _generate_synthetic_rgb(base_rgb, seed=42)
    else:
        print(f"[fetch_open_drone] Successfully streamed 8 ha crop from OAM: {provenance['title']} ({provenance['crs']})")

    # Compute WGS84 bounding box & center for downstream D2/D5 generation
    with rasterio.open(base_rgb) as src:
        b = src.bounds
        tf = Transformer.from_crs(src.crs, "EPSG:4326", always_xy=True)
        lon_min, lat_min = tf.transform(b.left, b.bottom)
        lon_max, lat_max = tf.transform(b.right, b.top)
        provenance["bbox_wgs84"] = [lon_min, lat_min, lon_max, lat_max]
        provenance["bbox_metric"] = [b.left, b.bottom, b.right, b.top]

    f1 = _derive_flight_surfaces(base_rgb, base_dir / "FL-2026-06-20-PA1", "FL-2026-06-20-PA1", grazed_p3=False, seed=101)
    f2 = _derive_flight_surfaces(base_rgb, base_dir / "FL-2026-07-14-PA1", "FL-2026-07-14-PA1", grazed_p3=True, seed=202)

    meta = {"provenance": provenance, "flights": {"FL-2026-06-20-PA1": f1, "FL-2026-07-14-PA1": f2}}
    (base_dir / "open_drone_manifest.json").write_text(json.dumps(meta, indent=2), encoding="utf-8")
    return meta


if __name__ == "__main__":
    info = prepare_two_demo_flights(Path("/app/data/drone_raw"))
    print(json.dumps(info["provenance"], indent=2))
