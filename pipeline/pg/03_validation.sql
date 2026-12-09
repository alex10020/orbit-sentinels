-- Orbital Sentinel -- validation checks and downstream queries (PostgreSQL, several snapshots)
-- Run:  python pipeline/pg/validate.py
-- Each query follows a "-- name:" line. A query with a "status" column is a check:
-- FAIL sets the exit code; WARN is a known, explained deviation; INFO has no agreed tolerance to judge it by.

-- name: V1 load completeness per file (rows read = loaded + rejected; loaded rows are in the table)
SELECT r.source, r.file_name, r.rows_read, r.rows_loaded, r.rows_rejected,
       t.rows_in_table, j.rejects_stored,
       CASE WHEN r.rows_read = r.rows_loaded + r.rows_rejected
             AND t.rows_in_table = r.rows_loaded AND j.rejects_stored = r.rows_rejected
            THEN 'PASS' ELSE 'FAIL' END AS status
FROM ingestion_run r
CROSS JOIN LATERAL (SELECT CASE r.source
        WHEN 'gp'         THEN (SELECT count(*) FROM snapshot_member  x WHERE x.ingestion_run_id = r.run_id)
        WHEN 'boxscore'   THEN (SELECT count(*) FROM country_boxscore x WHERE x.ingestion_run_id = r.run_id)
        WHEN 'alerts'     THEN (SELECT count(*) FROM conjunction_alert x WHERE x.ingestion_run_id = r.run_id)
        WHEN 'cdm'        THEN (SELECT count(*) FROM cdm_public       x WHERE x.ingestion_run_id = r.run_id)
        WHEN 'engine_run' THEN (SELECT count(*) FROM engine_run       x WHERE x.ingestion_run_id = r.run_id)
     END AS rows_in_table) t
CROSS JOIN LATERAL (SELECT count(*) AS rejects_stored FROM ingest_reject j WHERE j.run_id = r.run_id) j
WHERE r.status = 'succeeded'
ORDER BY r.started_utc;

-- name: V2 every file that failed to load was loaded later
SELECT count(*) AS unresolved_failures,
       string_agg(r.source || ' ' || r.file_name || ': ' || coalesce(r.error, r.status), '; ') AS files,
       CASE WHEN count(*) = 0 THEN 'PASS' ELSE 'FAIL' END AS status
FROM ingestion_run r
WHERE r.status IN ('failed', 'running')
  AND NOT EXISTS (SELECT 1 FROM ingestion_run s
                  WHERE s.source = r.source AND s.file_sha256 = r.file_sha256 AND s.status = 'succeeded');

-- name: V3 every snapshot has its catalog and boxscore, every engine run its alerts
SELECT s.snapshot_id,
       (SELECT count(*) FROM snapshot_member  m WHERE m.snapshot_id = s.snapshot_id) AS objects,
       (SELECT count(*) FROM country_boxscore b WHERE b.snapshot_id = s.snapshot_id) AS boxscore_rows,
       (SELECT count(*) FROM cdm_public       c WHERE c.snapshot_id = s.snapshot_id) AS cdms,
       (SELECT string_agg(engine_run_id, ', ') FROM engine_run e WHERE e.snapshot_id = s.snapshot_id) AS engine_runs,
       CASE WHEN (SELECT count(*) FROM snapshot_member  m WHERE m.snapshot_id = s.snapshot_id) > 0
             AND (SELECT count(*) FROM country_boxscore b WHERE b.snapshot_id = s.snapshot_id) > 0
            THEN 'PASS' ELSE 'FAIL' END AS status
FROM catalog_snapshot s ORDER BY s.snapshot_id;

-- name: V4 each snapshot member points to an element set of the same object
SELECT m.snapshot_id, count(*) AS members,
       count(*) FILTER (WHERE e.norad_cat_id <> m.norad_cat_id) AS mismatched,
       CASE WHEN count(*) FILTER (WHERE e.norad_cat_id <> m.norad_cat_id) = 0 THEN 'PASS' ELSE 'FAIL' END AS status
FROM snapshot_member m JOIN element_set e USING (gp_id)
GROUP BY m.snapshot_id ORDER BY 1;

-- name: V5 cross-source reconciliation per snapshot: on-orbit objects, catalog vs boxscore
SELECT s.snapshot_id,
       (SELECT count(*) FROM snapshot_member m WHERE m.snapshot_id = s.snapshot_id AND m.decay_date IS NULL) AS gp_on_orbit,
       (SELECT sum(orbital_total_count) FROM country_boxscore b WHERE b.snapshot_id = s.snapshot_id) AS boxscore_on_orbit,
       (SELECT count(*) FROM snapshot_member m WHERE m.snapshot_id = s.snapshot_id AND m.decay_date IS NULL)
     - (SELECT sum(orbital_total_count) FROM country_boxscore b WHERE b.snapshot_id = s.snapshot_id) AS difference,
       'INFO' AS status
FROM catalog_snapshot s ORDER BY 1;

-- name: V6 objects reported decayed in one snapshot and on orbit in a later one
SELECT a.snapshot_id AS earlier, b.snapshot_id AS later, count(*) AS objects, 'INFO' AS status
FROM snapshot_member a
JOIN snapshot_member b ON b.norad_cat_id = a.norad_cat_id AND b.snapshot_id > a.snapshot_id
WHERE a.decay_date IS NOT NULL AND b.decay_date IS NULL
GROUP BY 1, 2;

-- name: V7 engine reconciliation per run: SQL screening filter vs objects the engine propagated
-- WARN: the gap equals the objects that pass every filter but are already decayed in the snapshot,
-- i.e. the engine was fed the full catalog instead of the on-orbit subset (the 31 Oct run was).
WITH sql_side AS (
    SELECT r.engine_run_id, count(v.norad_cat_id) AS sql_screenable
    FROM engine_run r LEFT JOIN v_screenable_object v USING (engine_run_id) GROUP BY 1),
decayed AS (
    SELECT r.engine_run_id, count(v.norad_cat_id) AS decayed_passing_filters
    FROM engine_run r
    LEFT JOIN v_snapshot_object v ON v.snapshot_id = r.snapshot_id AND NOT v.on_orbit
          AND v.regime = 'LEO' AND v.period_min < 225
          AND EXTRACT(EPOCH FROM (r.window_start_utc - v.epoch_utc)) / 86400.0 <= r.max_epoch_age_days
    GROUP BY 1)
SELECT r.engine_run_id, r.snapshot_id, s.sql_screenable, r.objects_screened AS engine_screened,
       s.sql_screenable - r.objects_screened AS difference, d.decayed_passing_filters,
       CASE WHEN s.sql_screenable = r.objects_screened THEN 'PASS'
            WHEN s.sql_screenable + d.decayed_passing_filters = r.objects_screened THEN 'WARN'
            ELSE 'FAIL' END AS status
FROM engine_run r JOIN sql_side s USING (engine_run_id) JOIN decayed d USING (engine_run_id)
ORDER BY 1;

-- name: V8 alerts per run match the engine's distinct-encounter count
SELECT r.engine_run_id, r.distinct_encounters AS engine_encounters, count(a.norad_1) AS alert_rows,
       CASE WHEN count(a.norad_1) = r.distinct_encounters THEN 'PASS' ELSE 'FAIL' END AS status
FROM engine_run r LEFT JOIN conjunction_alert a USING (engine_run_id)
GROUP BY r.engine_run_id, r.distinct_encounters ORDER BY 1;

-- name: V9 alerts stay inside the run's own limits (miss distance <= threshold, TCA inside the window)
SELECT r.engine_run_id, count(a.norad_1) AS alerts,
       count(a.norad_1) FILTER (WHERE a.miss_distance_km > r.threshold_km) AS beyond_threshold,
       -- refinement may move a TCA up to one step outside the window (see console.py)
       count(a.norad_1) FILTER (WHERE a.tca_utc < r.window_start_utc - r.step_minutes * INTERVAL '1 minute'
                                   OR a.tca_utc > r.window_start_utc + r.window_hours * INTERVAL '1 hour'
                                                 + r.step_minutes * INTERVAL '1 minute') AS outside_window,
       CASE WHEN count(a.norad_1) FILTER (WHERE a.miss_distance_km > r.threshold_km) = 0
             AND count(a.norad_1) FILTER (WHERE a.tca_utc < r.window_start_utc - r.step_minutes * INTERVAL '1 minute'
                                         OR a.tca_utc > r.window_start_utc + r.window_hours * INTERVAL '1 hour'
                                                       + r.step_minutes * INTERVAL '1 minute') = 0
            THEN 'PASS' ELSE 'FAIL' END AS status
FROM engine_run r LEFT JOIN conjunction_alert a USING (engine_run_id)
GROUP BY r.engine_run_id ORDER BY 1;

-- name: V10 physical plausibility: alerts faster than the run's screening speed (could have been missed)
SELECT r.engine_run_id, r.screening_speed_km_s, round(max(a.relative_speed_km_s)::numeric, 2) AS max_rel_km_s,
       count(*) FILTER (WHERE a.above_screening_speed) AS above_screening_speed, 'INFO' AS status
FROM engine_run r JOIN conjunction_alert a USING (engine_run_id)
GROUP BY r.engine_run_id, r.screening_speed_km_s ORDER BY 1;

-- name: V11 generated time grid has one row per propagation step
SELECT r.engine_run_id, (r.window_hours * 60 / r.step_minutes)::int AS expected_steps, count(g.step_index) AS grid_rows,
       CASE WHEN count(g.step_index) = (r.window_hours * 60 / r.step_minutes)::int THEN 'PASS' ELSE 'FAIL' END AS status
FROM engine_run r LEFT JOIN forecast_time_grid g USING (engine_run_id)
GROUP BY r.engine_run_id, r.window_hours, r.step_minutes ORDER BY 1;

-- name: V12 CDM recall per run: in-scope public CDM encounters the engine also flagged (pair + TCA within 30 min)
WITH scope AS (
    SELECT r.engine_run_id, c.norad_1, c.norad_2, c.tca_utc
    FROM engine_run r
    JOIN v_cdm_encounter c ON c.snapshot_id = r.snapshot_id
    WHERE c.tca_utc BETWEEN r.window_start_utc AND r.window_start_utc + r.window_hours * INTERVAL '1 hour'
      AND c.min_rng_m <= r.threshold_km * 1000
      AND EXISTS (SELECT 1 FROM v_screenable_object v WHERE v.engine_run_id = r.engine_run_id AND v.norad_cat_id = c.norad_1)
      AND EXISTS (SELECT 1 FROM v_screenable_object v WHERE v.engine_run_id = r.engine_run_id AND v.norad_cat_id = c.norad_2))
SELECT s.engine_run_id, count(*) AS cdm_encounters_in_scope,
       count(*) FILTER (WHERE EXISTS (SELECT 1 FROM conjunction_alert a
                         WHERE a.engine_run_id = s.engine_run_id AND a.norad_1 = s.norad_1 AND a.norad_2 = s.norad_2
                           AND abs(EXTRACT(EPOCH FROM (a.tca_utc - s.tca_utc))) <= 1800)) AS matched,
       'INFO' AS status
FROM scope s GROUP BY s.engine_run_id ORDER BY 1;

-- name: V13 alerts involving an object the snapshot already reports as decayed (phantom encounters)
SELECT a.engine_run_id, count(*) AS alerts,
       count(*) FILTER (WHERE m1.decay_date IS NOT NULL OR m2.decay_date IS NOT NULL) AS involving_decayed_object,
       CASE WHEN count(*) FILTER (WHERE m1.decay_date IS NOT NULL OR m2.decay_date IS NOT NULL) = 0
            THEN 'PASS' ELSE 'WARN' END AS status
FROM conjunction_alert a
JOIN snapshot_member m1 ON m1.snapshot_id = a.snapshot_id AND m1.norad_cat_id = a.norad_1
JOIN snapshot_member m2 ON m2.snapshot_id = a.snapshot_id AND m2.norad_cat_id = a.norad_2
GROUP BY 1 ORDER BY 1;

-- name: Q1 snapshot comparison: on-orbit LEO objects by type
SELECT object_type,
       count(*) FILTER (WHERE snapshot_id = (SELECT min(snapshot_id) FROM catalog_snapshot)) AS first_snapshot,
       count(*) FILTER (WHERE snapshot_id = (SELECT max(snapshot_id) FROM catalog_snapshot)) AS last_snapshot
FROM v_snapshot_object WHERE on_orbit AND regime = 'LEO'
GROUP BY 1 ORDER BY 3 DESC;

-- name: Q2 engine runs side by side
SELECT r.engine_run_id, r.snapshot_id, r.screening_speed_km_s, r.screening_radius_km, r.objects_screened,
       count(a.norad_1) AS alerts, count(a.norad_1) FILTER (WHERE a.miss_distance_km < 1) AS under_1km,
       round(r.wall_clock_s) AS wall_clock_s
FROM engine_run r LEFT JOIN conjunction_alert a USING (engine_run_id)
GROUP BY r.engine_run_id ORDER BY 1;

-- name: Q3 ten closest approaches of the latest run, with owners and position
SELECT a.tca_utc, a.name_1, a.owner_1, a.name_2, a.owner_2, round((a.miss_distance_km * 1000)::numeric) AS miss_m,
       round(a.relative_speed_km_s::numeric, 2) AS rel_km_s, round(a.lat_deg::numeric, 1) AS lat, round(a.lon_deg::numeric, 1) AS lon
FROM v_alert a
WHERE a.engine_run_id = (SELECT max(engine_run_id) FROM engine_run)
ORDER BY a.miss_distance_km LIMIT 10;

-- name: Q4 sub-km encounters of the latest run by owner pair
SELECT LEAST(owner_1, owner_2) || ' x ' || GREATEST(owner_1, owner_2) AS owner_pair, count(*) AS under_1km
FROM v_alert
WHERE engine_run_id = (SELECT max(engine_run_id) FROM engine_run) AND miss_distance_km < 1
GROUP BY 1 ORDER BY 2 DESC LIMIT 8;

-- name: Q5 hourly encounter load of each run, from the generated time grid (first six hours)
SELECT g.engine_run_id, g.hour_of_run, count(a.norad_1) AS encounters,
       count(a.norad_1) FILTER (WHERE a.type_1 = 'DEBRIS' OR a.type_2 = 'DEBRIS') AS involving_debris
FROM (SELECT engine_run_id, hour_of_run, min(t_utc) AS h0, max(t_utc) AS h1
      FROM forecast_time_grid GROUP BY 1, 2) g
LEFT JOIN conjunction_alert a ON a.engine_run_id = g.engine_run_id
      AND a.tca_utc >= g.h0 AND a.tca_utc < g.h1 + INTERVAL '1 minute'
WHERE g.hour_of_run < 6
GROUP BY 1, 2 ORDER BY 1, 2;

-- name: V14 Pc estimates per run: every alert has a pc row at the default sigma (1 km), pc and pc_max in [0,1], pc <= pc_max
-- pc_estimate is created and filled by python pipeline/pg/pc.py (04_pc.sql): a run loaded after the last pc.py run FAILs here.
WITH al AS (SELECT engine_run_id, count(*) AS alerts FROM conjunction_alert GROUP BY 1),
pc AS (
    SELECT engine_run_id,
           count(*) FILTER (WHERE sigma_km = 1) AS pc_rows_sigma_1,
           count(*) AS pc_rows_all_sigmas, count(DISTINCT sigma_km) AS sigmas,
           -- NaN sorts above every number in PostgreSQL, so it lands here too
           count(*) FILTER (WHERE NOT (pc BETWEEN 0 AND 1 AND pc_max BETWEEN 0 AND 1)) AS out_of_range,
           -- pc_max is a numerical maximum: allow a relative tolerance
           count(*) FILTER (WHERE pc > pc_max * (1 + 1e-9)) AS pc_above_pc_max
    FROM pc_estimate GROUP BY 1)
SELECT r.engine_run_id, coalesce(al.alerts, 0) AS alerts, coalesce(pc.pc_rows_sigma_1, 0) AS pc_rows_sigma_1,
       coalesce(pc.pc_rows_all_sigmas, 0) AS pc_rows_all_sigmas, coalesce(pc.sigmas, 0) AS sigmas,
       coalesce(pc.out_of_range, 0) AS out_of_range, coalesce(pc.pc_above_pc_max, 0) AS pc_above_pc_max,
       CASE WHEN coalesce(pc.pc_rows_sigma_1, 0) = coalesce(al.alerts, 0)
             AND coalesce(pc.out_of_range, 0) = 0 AND coalesce(pc.pc_above_pc_max, 0) = 0
            THEN 'PASS' ELSE 'FAIL' END AS status
FROM engine_run r LEFT JOIN al USING (engine_run_id) LEFT JOIN pc USING (engine_run_id)
ORDER BY 1;

-- name: Q6 Pc vs public CDMs per matched encounter: our Pc (assumed sigma, our miss distance) next to the official PC
-- Scope and matching as V12. ratio_sigma_1 = our pc at sigma 1 km / CDM max PC; pc_by_sigma_km lists every sigma computed.
WITH scope AS (
    SELECT r.engine_run_id, c.norad_1, c.norad_2, c.tca_utc, c.min_rng_m, c.max_pc
    FROM engine_run r
    JOIN v_cdm_encounter c ON c.snapshot_id = r.snapshot_id
    WHERE c.tca_utc BETWEEN r.window_start_utc AND r.window_start_utc + r.window_hours * INTERVAL '1 hour'
      AND c.min_rng_m <= r.threshold_km * 1000
      AND EXISTS (SELECT 1 FROM v_screenable_object v WHERE v.engine_run_id = r.engine_run_id AND v.norad_cat_id = c.norad_1)
      AND EXISTS (SELECT 1 FROM v_screenable_object v WHERE v.engine_run_id = r.engine_run_id AND v.norad_cat_id = c.norad_2)),
m AS (
    SELECT s.*, a.miss_distance_km
    FROM scope s
    JOIN conjunction_alert a ON a.engine_run_id = s.engine_run_id AND a.norad_1 = s.norad_1 AND a.norad_2 = s.norad_2
                            AND abs(EXTRACT(EPOCH FROM (a.tca_utc - s.tca_utc))) <= 1800)
SELECT m.engine_run_id, m.norad_1, m.norad_2, m.tca_utc AS cdm_tca_utc, m.min_rng_m AS cdm_min_rng_m,
       round((m.miss_distance_km * 1000)::numeric, 1) AS our_miss_m, d.hbr_m, m.max_pc AS cdm_max_pc,
       trim(to_char(d.pc, '9.99EEEE')) AS pc_sigma_1, trim(to_char(d.pc / nullif(m.max_pc, 0), '9.99EEEE')) AS ratio_sigma_1,
       trim(to_char(d.pc_max, '9.99EEEE')) AS pc_max,
       (SELECT string_agg(e.sigma_km || ': ' || trim(to_char(e.pc, '9.99EEEE')), ', ' ORDER BY e.sigma_km)
        FROM pc_estimate e
        WHERE e.engine_run_id = m.engine_run_id AND e.norad_1 = m.norad_1 AND e.norad_2 = m.norad_2) AS pc_by_sigma_km
FROM m
LEFT JOIN pc_estimate d ON d.engine_run_id = m.engine_run_id AND d.norad_1 = m.norad_1 AND d.norad_2 = m.norad_2
                       AND d.sigma_km = 1
ORDER BY m.engine_run_id, m.max_pc DESC NULLS LAST;

-- name: Q7 Pc vs public CDMs per assumed sigma: ratio ours/CDM, Spearman rank correlation, RMS log10 error (best_fit = lowest RMS)
-- Over the Q6 encounters with CDM PC > 0. cdm_pc_above_our_pc_max: CDM PCs that no isotropic sigma reaches with our miss and HBR.
WITH scope AS (
    SELECT r.engine_run_id, c.norad_1, c.norad_2, c.tca_utc, c.max_pc
    FROM engine_run r
    JOIN v_cdm_encounter c ON c.snapshot_id = r.snapshot_id
    WHERE c.tca_utc BETWEEN r.window_start_utc AND r.window_start_utc + r.window_hours * INTERVAL '1 hour'
      AND c.min_rng_m <= r.threshold_km * 1000
      AND EXISTS (SELECT 1 FROM v_screenable_object v WHERE v.engine_run_id = r.engine_run_id AND v.norad_cat_id = c.norad_1)
      AND EXISTS (SELECT 1 FROM v_screenable_object v WHERE v.engine_run_id = r.engine_run_id AND v.norad_cat_id = c.norad_2)),
m AS (
    SELECT s.*
    FROM scope s
    JOIN conjunction_alert a ON a.engine_run_id = s.engine_run_id AND a.norad_1 = s.norad_1 AND a.norad_2 = s.norad_2
                            AND abs(EXTRACT(EPOCH FROM (a.tca_utc - s.tca_utc))) <= 1800),
p AS (
    SELECT m.engine_run_id, m.max_pc AS cdm_pc, e.sigma_km, e.pc, e.pc_max
    FROM m JOIN pc_estimate e ON e.engine_run_id = m.engine_run_id AND e.norad_1 = m.norad_1 AND e.norad_2 = m.norad_2
    WHERE m.max_pc > 0 AND e.pc > 0),
r AS (                        -- average ranks, so ties count as in Spearman's definition
    SELECT p.*,
           (rank() OVER (PARTITION BY engine_run_id, sigma_km ORDER BY pc)
             + (count(*) OVER (PARTITION BY engine_run_id, sigma_km, pc) - 1) / 2.0)::float8 AS rank_ours,
           (rank() OVER (PARTITION BY engine_run_id, sigma_km ORDER BY cdm_pc)
             + (count(*) OVER (PARTITION BY engine_run_id, sigma_km, cdm_pc) - 1) / 2.0)::float8 AS rank_cdm
    FROM p),
s AS (                        -- log() of a double precision is base 10 in PostgreSQL
    SELECT engine_run_id, sigma_km, count(*) AS compared,
           percentile_cont(0.5) WITHIN GROUP (ORDER BY pc / cdm_pc) AS ratio_median,
           min(pc / cdm_pc) AS ratio_min, max(pc / cdm_pc) AS ratio_max,
           corr(rank_ours, rank_cdm) AS spearman_rho,
           avg(log(pc / cdm_pc)) AS mean_log10_ratio,
           sqrt(avg(power(log(pc / cdm_pc), 2))) AS rms_log10_error,
           count(*) FILTER (WHERE cdm_pc > pc_max) AS cdm_pc_above_our_pc_max
    FROM r GROUP BY 1, 2)
SELECT s.engine_run_id,
       (SELECT count(*) FROM m WHERE m.engine_run_id = s.engine_run_id) AS matched_encounters,
       (SELECT count(*) FROM m WHERE m.engine_run_id = s.engine_run_id AND m.max_pc > 0) AS cdm_pc_positive,
       s.sigma_km, s.compared,
       trim(to_char(s.ratio_median, '9.99EEEE')) AS ratio_median, trim(to_char(s.ratio_min, '9.99EEEE')) AS ratio_min,
       trim(to_char(s.ratio_max, '9.99EEEE')) AS ratio_max, round(s.spearman_rho::numeric, 3) AS spearman_rho,
       round(s.mean_log10_ratio::numeric, 2) AS mean_log10_ratio, round(s.rms_log10_error::numeric, 2) AS rms_log10_error,
       s.cdm_pc_above_our_pc_max,
       CASE WHEN s.rms_log10_error = min(s.rms_log10_error) OVER (PARTITION BY s.engine_run_id)
            THEN 'best fit' ELSE '' END AS best_fit
FROM s ORDER BY s.engine_run_id, s.sigma_km;
