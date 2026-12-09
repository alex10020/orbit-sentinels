-- Orbital Sentinel -- probability of collision (Pc) per conjunction alert (PostgreSQL 18)
-- Filled by:  python pipeline/pg/pc.py   (applies this file first; idempotent, safe to run again)
--
-- Public GP/TLE data carries no covariance, so every Pc here is computed under an ASSUMED
-- isotropic position error sigma_km per object and per axis, and a hard-body radius taken from
-- the objects' RCS class. Method, assumptions and references: docstring of pc.py.

CREATE TABLE IF NOT EXISTS pc_estimate (
    engine_run_id  TEXT NOT NULL,
    norad_1        INTEGER NOT NULL,
    norad_2        INTEGER NOT NULL,
    sigma_km       DOUBLE PRECISION NOT NULL CHECK (sigma_km > 0),            -- assumed 1-sigma position error per object, per axis
    hbr_m          DOUBLE PRECISION NOT NULL CHECK (hbr_m > 0),               -- combined hard-body radius used (r1 + r2)
    pc             DOUBLE PRECISION NOT NULL CHECK (pc BETWEEN 0 AND 1),      -- 2D Pc at this sigma (NaN fails the check)
    pc_max         DOUBLE PRECISION NOT NULL CHECK (pc_max BETWEEN 0 AND 1),  -- maximum over sigma: sigma-free bound, isotropic covariances only
    PRIMARY KEY (engine_run_id, norad_1, norad_2, sigma_km),
    -- derived data: it goes when its alert goes
    FOREIGN KEY (engine_run_id, norad_1, norad_2)
        REFERENCES conjunction_alert (engine_run_id, norad_1, norad_2) ON DELETE CASCADE
);

-- One row per alert with its Pc at the default sigma (1 km); LEFT JOIN keeps alerts not yet computed (pc NULL).
CREATE OR REPLACE VIEW v_alert_pc AS
SELECT a.*, o1.rcs_size AS rcs_size_1, o2.rcs_size AS rcs_size_2,
       p.sigma_km, p.hbr_m, p.pc, p.pc_max
FROM conjunction_alert a
JOIN space_object o1 ON o1.norad_cat_id = a.norad_1
JOIN space_object o2 ON o2.norad_cat_id = a.norad_2
LEFT JOIN pc_estimate p ON p.engine_run_id = a.engine_run_id AND p.norad_1 = a.norad_1
                       AND p.norad_2 = a.norad_2 AND p.sigma_km = 1.0;
