-- Fleet Agent : schéma de base de données (semaine 1)
-- PostgreSQL 16 + PostGIS. TimescaleDB utilisé s'il est installé (image Docker timescaledb-ha).

CREATE EXTENSION IF NOT EXISTS postgis;

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_available_extensions WHERE name = 'timescaledb') THEN
        CREATE EXTENSION IF NOT EXISTS timescaledb;
    ELSE
        RAISE NOTICE 'TimescaleDB absent : la table telemetry reste une table PostgreSQL classique.';
    END IF;
END $$;

-- ---------------------------------------------------------------
-- Référentiel
-- ---------------------------------------------------------------
CREATE TABLE IF NOT EXISTS depots (
    id          TEXT PRIMARY KEY,
    nom         TEXT NOT NULL,
    geom        GEOGRAPHY(POINT, 4326) NOT NULL,
    rayon_m     INTEGER NOT NULL DEFAULT 400          -- rayon de la zone du dépôt
);

-- Zone d'exploitation autorisée (geofence globale)
CREATE TABLE IF NOT EXISTS zones (
    id          TEXT PRIMARY KEY,
    nom         TEXT NOT NULL,
    geom        GEOGRAPHY(POLYGON, 4326) NOT NULL
);

CREATE TABLE IF NOT EXISTS vehicles (
    id                  TEXT PRIMARY KEY,
    type                TEXT NOT NULL CHECK (type IN ('camion', 'chariot', 'engin')),
    modele              TEXT NOT NULL,
    capacite_kg         INTEGER NOT NULL,
    depot_id            TEXT NOT NULL REFERENCES depots(id),
    statut              TEXT NOT NULL DEFAULT 'disponible'
                        CHECK (statut IN ('disponible', 'en_mission', 'en_panne', 'en_entretien')),
    km_total            DOUBLE PRECISION NOT NULL DEFAULT 0,
    heures_moteur       DOUBLE PRECISION NOT NULL DEFAULT 0,
    intervalle_km       INTEGER,                      -- entretien tous les X km (camions)
    intervalle_h        INTEGER,                      -- entretien toutes les Y heures (chariots, engins)
    dernier_entretien_km DOUBLE PRECISION NOT NULL DEFAULT 0,
    dernier_entretien_h  DOUBLE PRECISION NOT NULL DEFAULT 0,
    mis_a_jour_le       TIMESTAMPTZ                 -- horodatage du dernier message reçu
);

CREATE TABLE IF NOT EXISTS drivers (
    id              TEXT PRIMARY KEY,
    nom             TEXT NOT NULL,
    permis          TEXT[] NOT NULL,                  -- ex. {C, CACES3}
    depot_id        TEXT NOT NULL REFERENCES depots(id),
    score_conduite  REAL                              -- calculé en semaine 4

);

-- ---------------------------------------------------------------
-- Flux temps réel
-- ---------------------------------------------------------------
CREATE TABLE IF NOT EXISTS telemetry (
    ts              TIMESTAMPTZ NOT NULL,
    vehicle_id      TEXT NOT NULL REFERENCES vehicles(id),
    driver_id       TEXT,
    geom            GEOGRAPHY(POINT, 4326) NOT NULL,
    vitesse_kmh     REAL,
    regime_rpm      REAL,
    carburant_pct   REAL,
    conso_lh        REAL,
    temp_moteur_c   REAL,
    tension_v       REAL,
    accel_ms2       REAL,
    odometre_km     DOUBLE PRECISION,
    heures_moteur   DOUBLE PRECISION,
    statut          TEXT
);

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_extension WHERE extname = 'timescaledb') THEN
        PERFORM create_hypertable('telemetry', 'ts', if_not_exists => TRUE);
    END IF;
END $$;

CREATE INDEX IF NOT EXISTS idx_telemetry_vehicle_ts ON telemetry (vehicle_id, ts DESC);
CREATE INDEX IF NOT EXISTS idx_telemetry_geom ON telemetry USING GIST (geom);

CREATE TABLE IF NOT EXISTS fault_codes (
    id          BIGSERIAL PRIMARY KEY,
    ts          TIMESTAMPTZ NOT NULL,
    vehicle_id  TEXT NOT NULL REFERENCES vehicles(id),
    code_dtc    TEXT NOT NULL,                        -- ex. P0217
    description TEXT,
    severite    TEXT NOT NULL CHECK (severite IN ('info', 'warning', 'critique'))
);
CREATE INDEX IF NOT EXISTS idx_fault_vehicle_ts ON fault_codes (vehicle_id, ts DESC);

-- ---------------------------------------------------------------
-- Métier (remplies à partir de la semaine 2)
-- ---------------------------------------------------------------
CREATE TABLE IF NOT EXISTS alerts (
    id          BIGSERIAL PRIMARY KEY,
    ts          TIMESTAMPTZ NOT NULL DEFAULT now(),
    vehicle_id  TEXT NOT NULL REFERENCES vehicles(id),
    type        TEXT NOT NULL,                        -- code_defaut, surchauffe, sortie_zone, surconsommation...
    severite    TEXT NOT NULL CHECK (severite IN ('info', 'warning', 'critique')),
    message     TEXT,
    acquittee   BOOLEAN NOT NULL DEFAULT FALSE,
    acquittee_par TEXT,
    acquittee_le  TIMESTAMPTZ
);

-- Semaine 2 : colonnes ajoutées (ALTER pour mettre à jour une base existante)
ALTER TABLE alerts ADD COLUMN IF NOT EXISTS cle TEXT;            -- clé de déduplication, ex. code_defaut:P0217
ALTER TABLE alerts ADD COLUMN IF NOT EXISTS details JSONB;
ALTER TABLE alerts ADD COLUMN IF NOT EXISTS resolue_le TIMESTAMPTZ;
CREATE INDEX IF NOT EXISTS idx_alerts_open ON alerts (vehicle_id, cle) WHERE resolue_le IS NULL;
CREATE INDEX IF NOT EXISTS idx_telemetry_ts ON telemetry (ts);

-- Point de reprise des services (dernier instant traité)
CREATE TABLE IF NOT EXISTS service_state (
    service     TEXT PRIMARY KEY,
    dernier_ts  TIMESTAMPTZ NOT NULL
);

CREATE TABLE IF NOT EXISTS maintenance_orders (
    id          BIGSERIAL PRIMARY KEY,
    vehicle_id  TEXT NOT NULL REFERENCES vehicles(id),
    type        TEXT NOT NULL CHECK (type IN ('preventif', 'correctif', 'predictif')),
    motif       TEXT,
    date_prevue DATE NOT NULL,
    statut      TEXT NOT NULL DEFAULT 'planifie'
                CHECK (statut IN ('propose', 'planifie', 'en_cours', 'termine', 'annule')),
    cout_mad    NUMERIC(10, 2),
    cree_le     TIMESTAMPTZ NOT NULL DEFAULT now(),
    cloture_le  TIMESTAMPTZ
);

CREATE TABLE IF NOT EXISTS missions (
    id                    BIGSERIAL PRIMARY KEY,
    origine               GEOGRAPHY(POINT, 4326) NOT NULL,
    destination           GEOGRAPHY(POINT, 4326) NOT NULL,
    debut_prevu           TIMESTAMPTZ NOT NULL,
    charge_kg             INTEGER NOT NULL DEFAULT 0,
    type_vehicule_requis  TEXT NOT NULL CHECK (type_vehicule_requis IN ('camion', 'chariot', 'engin')),
    statut                TEXT NOT NULL DEFAULT 'a_affecter'
                          CHECK (statut IN ('a_affecter', 'affectee', 'en_cours', 'terminee', 'annulee'))
);

CREATE TABLE IF NOT EXISTS assignments (
    mission_id  BIGINT PRIMARY KEY REFERENCES missions(id),
    vehicle_id  TEXT NOT NULL REFERENCES vehicles(id),
    driver_id   TEXT REFERENCES drivers(id),
    score       REAL,                                 -- coût calculé par l'optimiseur
    valide_par  TEXT,                                 -- validation humaine (BF10)
    valide_le   TIMESTAMPTZ
);

-- Journal des décisions de l'agent (BNF5)
CREATE TABLE IF NOT EXISTS agent_log (
    id          BIGSERIAL PRIMARY KEY,
    ts          TIMESTAMPTZ NOT NULL DEFAULT now(),
    outil       TEXT NOT NULL,
    entree      JSONB,
    sortie      JSONB,
    valide      BOOLEAN
);

-- ---------------------------------------------------------------
-- Vue pratique : dernière position connue de chaque véhicule
-- ---------------------------------------------------------------
CREATE OR REPLACE VIEW v_last_position AS
SELECT DISTINCT ON (t.vehicle_id)
       t.vehicle_id, v.type, t.ts, t.statut,
       ST_Y(t.geom::geometry) AS lat, ST_X(t.geom::geometry) AS lon,
       t.vitesse_kmh, t.carburant_pct, t.temp_moteur_c
FROM telemetry t
JOIN vehicles v ON v.id = t.vehicle_id
ORDER BY t.vehicle_id, t.ts DESC;

-- Semaine 4
ALTER TABLE drivers ADD COLUMN IF NOT EXISTS details_conduite JSONB;

-- Semaine 5
ALTER TABLE missions ADD COLUMN IF NOT EXISTS duree_min INTEGER NOT NULL DEFAULT 60;
ALTER TABLE missions ADD COLUMN IF NOT EXISTS depot_id TEXT REFERENCES depots(id);

-- Semaine 6
ALTER TABLE vehicles ADD COLUMN IF NOT EXISTS risque_panne REAL;
