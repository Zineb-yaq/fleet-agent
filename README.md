# Fleet Agent : agent IA de gestion de flotte industrielle

Supervision temps réel, maintenance, analyse de conduite et affectation d'une flotte mixte (camions, chariots, engins).

**État : semaine 1.** Référentiel, base de données, simulateur de télémétrie et ingestion MQTT.

## Démarrage rapide (Docker)

```bash
docker compose up --build
```

Services lancés : PostgreSQL (TimescaleDB + PostGIS), Mosquitto, seed du référentiel, ingestion, simulateur (30 véhicules, temps accéléré x10).

Variables utiles :

```bash
VEHICLES=50 SPEED_FACTOR=20 docker compose up --build
```

## Démarrage sans Docker

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt

# base PostgreSQL + PostGIS locale, broker Mosquitto local
python -m scripts.seed_db --dsn postgresql://fleet:fleet@localhost:5432/fleet
python -m ingestion.ingest &
python -m simulator.simulator --output mqtt --speed-factor 10
```

## Générer un historique

```bash
# 7 jours simulés en CSV, puis chargement en base
python -m simulator.simulator --output csv --duration-min 10080 --tick 30 --no-sleep \
       --start 2026-12-07T00:00:00+00:00 --out-dir data/sim7d
python -m ingestion.ingest --csv-dir data/sim7d
```

Avec `--tick 5`, 7 jours et 30 véhicules produisent environ 3,6 millions de lignes (450 Mo de CSV). `--tick 30` divise ce volume par 6.

`data/sim*/anomalies_truth.csv` contient la vérité terrain des anomalies injectées. Ne la chargez pas en base : elle sert uniquement à évaluer la détection.

## Requêtes de contrôle

```sql
SELECT count(*) FROM telemetry;
SELECT * FROM v_last_position;
SELECT vehicle_id, code_dtc, severite, ts FROM fault_codes ORDER BY ts DESC LIMIT 20;

-- messages hors de la zone d'exploitation
SELECT t.vehicle_id, count(*)
FROM telemetry t, zones z
WHERE NOT ST_Intersects(t.geom, z.geom)
GROUP BY 1;
```

## Structure

```text
common/fleet.py          définition déterministe de la flotte (partagée)
simulator/simulator.py   génération de télémétrie + injection d'anomalies
ingestion/ingest.py      MQTT ou CSV vers PostgreSQL
scripts/seed_db.py       schéma + référentiel
db/schema.sql            schéma complet
infra/mosquitto.conf     configuration du broker
DECISIONS.md             choix techniques justifiés
```

## Données

Toutes les données sont simulées. Les coordonnées (Casablanca, Mohammedia) sont approximatives. Les jeux publics VED et SCANIA Component X serviront à partir des semaines 4 et 6.
