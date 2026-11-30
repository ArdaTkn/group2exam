CREATE EXTENSION IF NOT EXISTS postgis;
CREATE EXTENSION IF NOT EXISTS timescaledb;

CREATE TABLE IF NOT EXISTS system_settings (
    key TEXT PRIMARY KEY,
    value JSONB NOT NULL,
    updated_utc TIMESTAMPTZ NOT NULL DEFAULT now()
);

INSERT INTO system_settings (key, value) VALUES
('risk_model', '{"w0": -3.0, "w_h": 2.0, "w_w": 1.5, "w_k": 1.5, "w_m": 0.8, "w_z": 0.7, "w_r": 1.0, "h_ref": 5.0, "t_base": 10.0, "risk_low": 0.35, "risk_high": 0.65, "model_version": "pr-1.3.0"}'::jsonb),
('sheep_scoring', '{"rule_mode": "spec", "pcv_watch": 22.0, "pcv_action": 19.0, "pcv_critical": 15.0, "hb_watch": 85.0, "hb_action": 70.0, "hb_critical": 55.0, "tp_watch": 60.0, "tp_action": 52.0, "tp_critical": 45.0, "alb_watch": 25.0, "alb_action": 22.0, "alb_critical": 18.0, "eos_watch": 6.0, "eos_action": 10.0, "fec_watch": 500, "fec_action": 1000, "fec_critical": 3000, "model_version": "rules-1.1.0"}'::jsonb),
('decision_rules', '{"share_high_threshold": 0.30, "sheep_bad_threshold": 0.20, "min_rest_days": 21, "target_min_grass_cm": 8.0, "mode": "recommendation"}'::jsonb)
ON CONFLICT (key) DO NOTHING;

CREATE TABLE IF NOT EXISTS paddock (
    paddock_id TEXT PRIMARY KEY,
    pasture_id TEXT NOT NULL,
    zone_type TEXT NOT NULL,
    area_ha REAL,
    valid_from DATE,
    geom geometry(Polygon, 4326) NOT NULL
);

CREATE TABLE IF NOT EXISTS zone_feature (
    zone_id TEXT PRIMARY KEY,
    pasture_id TEXT NOT NULL,
    paddock_id TEXT,
    zone_type TEXT NOT NULL,
    geom geometry(Polygon, 4326) NOT NULL
);

CREATE TABLE IF NOT EXISTS grid_cell (
    cell_id TEXT PRIMARY KEY,
    pasture_id TEXT NOT NULL,
    paddock_id TEXT,
    zone_type TEXT,
    row_idx INT,
    col_idx INT,
    geom geometry(Polygon, 4326) NOT NULL
);

CREATE TABLE IF NOT EXISTS flight (
    flight_id TEXT PRIMARY KEY,
    pasture_id TEXT NOT NULL,
    date_utc TIMESTAMPTZ NOT NULL,
    drone TEXT,
    source_note TEXT,
    crs TEXT,
    gsd_cm REAL,
    ortho_uri TEXT,
    dsm_uri TEXT,
    dtm_uri TEXT,
    chm_uri TEXT,
    ndvi_uri TEXT,
    stac_uri TEXT,
    bbox_json JSONB,
    chm_cal_a REAL,
    chm_cal_b REAL,
    chm_r2 REAL,
    chm_rmse_cm REAL,
    metadata_json JSONB
);

CREATE TABLE IF NOT EXISTS grass_measurement (
    measure_id TEXT PRIMARY KEY,
    date_utc TIMESTAMPTZ NOT NULL,
    pasture_id TEXT NOT NULL,
    paddock_id TEXT,
    lat DOUBLE PRECISION NOT NULL,
    lon DOUBLE PRECISION NOT NULL,
    height_cm REAL NOT NULL,
    method TEXT,
    operator TEXT,
    note TEXT,
    geom geometry(Point, 4326)
);

CREATE TABLE IF NOT EXISTS weather_hourly (
    station_id TEXT NOT NULL,
    ts_utc TIMESTAMPTZ NOT NULL,
    t_air_c REAL,
    rh_pct REAL,
    precip_mm REAL,
    wind_ms REAL,
    solar_wm2 REAL,
    leaf_wet_min REAL,
    soil_moist_10cm_pct REAL,
    soil_t_10cm_c REAL,
    PRIMARY KEY (station_id, ts_utc)
);

SELECT create_hypertable('weather_hourly', 'ts_utc', if_not_exists => TRUE);

CREATE TABLE IF NOT EXISTS weather_daily (
    station_id TEXT NOT NULL,
    date DATE NOT NULL,
    t_mean REAL,
    t_min REAL,
    t_max REAL,
    precip_sum REAL,
    rh_mean REAL,
    soil_moist_mean REAL,
    gdd REAL,
    wet_day BOOLEAN,
    PRIMARY KEY (station_id, date)
);

CREATE TABLE IF NOT EXISTS animal (
    eid CHAR(15) PRIMARY KEY,
    visual_id TEXT NOT NULL,
    sex TEXT,
    birth_date DATE,
    breed TEXT,
    status TEXT DEFAULT 'active',
    group_id TEXT NOT NULL,
    group_from DATE
);

CREATE TABLE IF NOT EXISTS grazing_log (
    grazing_id TEXT PRIMARY KEY,
    group_id TEXT NOT NULL,
    pasture_id TEXT NOT NULL,
    paddock_id TEXT NOT NULL,
    period TSTZRANGE NOT NULL,
    head_count INT,
    entry_height_cm REAL,
    exit_height_cm REAL
);

CREATE TABLE IF NOT EXISTS blood_sample (
    sample_id TEXT PRIMARY KEY,
    eid CHAR(15) NOT NULL REFERENCES animal(eid),
    sampled_at TIMESTAMPTZ NOT NULL,
    reported_at TIMESTAMPTZ,
    lab_id TEXT,
    pcv_pct NUMERIC(4,1),
    hb_g_l NUMERIC(5,1),
    rbc_10e12_l NUMERIC(4,2),
    wbc_10e9_l NUMERIC(4,2),
    eos_pct NUMERIC(4,1),
    tp_g_l NUMERIC(4,1),
    alb_g_l NUMERIC(4,1),
    pepsinogen_u NUMERIC(6,2),
    famacha SMALLINT,
    fec_epg INT,
    bcs NUMERIC(3,1),
    weight_kg NUMERIC(5,1),
    comment TEXT,
    category TEXT,
    points INT,
    top_factors JSONB
);

CREATE TABLE IF NOT EXISTS dung_point (
    dung_id SERIAL PRIMARY KEY,
    flight_id TEXT REFERENCES flight(flight_id) ON DELETE CASCADE,
    pasture_id TEXT,
    confidence REAL,
    geom geometry(Point, 4326)
);

CREATE TABLE IF NOT EXISTS cell_day (
    cell_id TEXT REFERENCES grid_cell(cell_id) ON DELETE CASCADE,
    date DATE NOT NULL,
    pasture_id TEXT,
    paddock_id TEXT,
    zone_type TEXT,
    h_med_cm REAL,
    h_p10_cm REAL,
    share_below5cm REAL,
    ndvi REAL,
    dung_per_100m2 REAL,
    h_source TEXT,
    h_age_days INT,
    sheep_days_60d REAL,
    days_since_grazed INT,
    gdd_7_28 REAL,
    wet_days_7_28 SMALLINT,
    soil_moist_mean REAL,
    f_h REAL,
    f_w REAL,
    f_k REAL,
    f_m REAL,
    f_z REAL,
    f_r REAL,
    risk_score REAL,
    risk_class TEXT,
    risk_7d_score REAL,
    model_version TEXT,
    PRIMARY KEY (cell_id, date)
);

CREATE TABLE IF NOT EXISTS animal_day (
    eid CHAR(15) REFERENCES animal(eid) ON DELETE CASCADE,
    date DATE NOT NULL,
    group_id TEXT,
    paddock_id TEXT,
    exposure_mean REAL,
    exposure_max REAL,
    h_p10_paddock_cm REAL,
    short_grass_day REAL,
    PRIMARY KEY (eid, date)
);

CREATE TABLE IF NOT EXISTS decision (
    decision_id TEXT PRIMARY KEY,
    type TEXT NOT NULL,
    created_utc TIMESTAMPTZ NOT NULL,
    group_id TEXT,
    eid CHAR(15),
    visual_id TEXT,
    from_paddock TEXT,
    to_paddock TEXT,
    urgency TEXT,
    category TEXT,
    vet_within_hours INT,
    payload_json JSONB NOT NULL,
    notification_text TEXT,
    mode TEXT DEFAULT 'recommendation',
    status TEXT DEFAULT 'open',
    vet_outcome TEXT,
    reject_reason TEXT,
    model_versions JSONB,
    updated_utc TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS ingestion_audit (
    audit_id SERIAL PRIMARY KEY,
    created_utc TIMESTAMPTZ NOT NULL DEFAULT now(),
    dataset_type TEXT NOT NULL,
    filename TEXT,
    total_rows INT,
    accepted_rows INT,
    rejected_rows INT,
    errors_json JSONB
);

CREATE INDEX IF NOT EXISTS idx_grid_cell_geom ON grid_cell USING GIST (geom);
CREATE INDEX IF NOT EXISTS idx_paddock_geom ON paddock USING GIST (geom);
CREATE INDEX IF NOT EXISTS idx_zone_feature_geom ON zone_feature USING GIST (geom);
CREATE INDEX IF NOT EXISTS idx_dung_point_geom ON dung_point USING GIST (geom);
CREATE INDEX IF NOT EXISTS idx_cell_day_date ON cell_day (date);
CREATE INDEX IF NOT EXISTS idx_blood_sample_eid_sampled ON blood_sample (eid, sampled_at);
CREATE INDEX IF NOT EXISTS idx_decision_status ON decision (status);
