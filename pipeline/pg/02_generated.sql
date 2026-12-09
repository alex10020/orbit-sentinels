-- Orbital Sentinel -- datasets generated in SQL and curated views (PostgreSQL)

-- Forecast time grid for one engine run: one row per propagation step, built with generate_series.
CREATE OR REPLACE FUNCTION build_time_grid(p_run TEXT) RETURNS INTEGER
LANGUAGE sql AS $$
    WITH ins AS (
        INSERT INTO forecast_time_grid (engine_run_id, step_index, t_utc, hour_of_run)
        SELECT r.engine_run_id, i,
               r.window_start_utc + i * r.step_minutes * INTERVAL '1 minute',
               floor(i * r.step_minutes / 60)::int
        FROM engine_run r,
             generate_series(0, (r.window_hours * 60 / r.step_minutes)::int - 1) AS i
        WHERE r.engine_run_id = p_run
        ON CONFLICT DO NOTHING
        RETURNING 1)
    SELECT count(*)::int FROM ins;
$$;

-- Every object of every snapshot, with the element set it had and its state at that snapshot.
CREATE OR REPLACE VIEW v_snapshot_object AS
SELECT m.snapshot_id, s.snapshot_utc,
       o.norad_cat_id, o.object_id, o.object_name, o.object_type, o.country_code, o.rcs_size, o.launch_date,
       m.decay_date, (m.decay_date IS NULL) AS on_orbit,
       e.gp_id, e.epoch_utc, e.periapsis_km, e.apoapsis_km, e.inclination_deg, e.eccentricity, e.period_min,
       e.bstar, e.ephemeris_type,
       EXTRACT(EPOCH FROM (s.snapshot_utc - e.epoch_utc)) / 86400.0 AS epoch_age_days,
       r.regime
FROM snapshot_member m
JOIN catalog_snapshot s ON s.snapshot_id = m.snapshot_id
JOIN space_object o     ON o.norad_cat_id = m.norad_cat_id
JOIN element_set e      ON e.gp_id = m.gp_id
LEFT JOIN orbital_regime r
       ON e.periapsis_km > r.min_perigee_km
      AND (r.max_perigee_km IS NULL OR e.periapsis_km <= r.max_perigee_km);

-- The engine's screening filter, rewritten in SQL, per engine run:
-- on orbit in that snapshot, LEO perigee, near-Earth period, element set young enough at window start.
CREATE OR REPLACE VIEW v_screenable_object AS
SELECT r.engine_run_id, v.*,
       EXTRACT(EPOCH FROM (r.window_start_utc - v.epoch_utc)) / 86400.0 AS epoch_age_at_run_days
FROM engine_run r
JOIN v_snapshot_object v ON v.snapshot_id = r.snapshot_id
WHERE v.on_orbit
  AND v.regime = 'LEO'
  AND v.period_min < 225
  AND EXTRACT(EPOCH FROM (r.window_start_utc - v.epoch_utc)) / 86400.0 <= r.max_epoch_age_days;

-- Alerts with both owners attached.
CREATE OR REPLACE VIEW v_alert AS
SELECT a.*, o1.country_code AS owner_1, o2.country_code AS owner_2
FROM conjunction_alert a
JOIN space_object o1 ON o1.norad_cat_id = a.norad_1
JOIN space_object o2 ON o2.norad_cat_id = a.norad_2;

-- Public CDMs collapsed to encounters: mirrored copies (A,B)/(B,A) and successive updates of the
-- same event (TCAs within 30 minutes) become one row.
CREATE OR REPLACE VIEW v_cdm_encounter AS
WITH c AS (
    SELECT snapshot_id, LEAST(sat_1_id, sat_2_id) AS norad_1, GREATEST(sat_1_id, sat_2_id) AS norad_2,
           tca_utc, min_rng_m, pc, cdm_id
    FROM cdm_public),
s AS (
    SELECT c.*, LAG(tca_utc) OVER (PARTITION BY snapshot_id, norad_1, norad_2 ORDER BY tca_utc) AS prev_tca
    FROM c),
g AS (
    SELECT s.*, SUM(CASE WHEN prev_tca IS NULL OR tca_utc - prev_tca > INTERVAL '30 minutes' THEN 1 ELSE 0 END)
                OVER (PARTITION BY snapshot_id, norad_1, norad_2 ORDER BY tca_utc) AS encounter_no
    FROM s)
SELECT snapshot_id, norad_1, norad_2, encounter_no,
       MIN(tca_utc) AS tca_utc, MIN(min_rng_m) AS min_rng_m, MAX(pc) AS max_pc, COUNT(*) AS messages
FROM g
GROUP BY snapshot_id, norad_1, norad_2, encounter_no;
