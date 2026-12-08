"""Crée le schéma et insère le référentiel (dépôts, zone, véhicules, conducteurs).

    python -m scripts.seed_db --dsn postgresql://fleet:fleet@localhost:5432/fleet --vehicles 30
"""
from __future__ import annotations

import argparse
import time
from pathlib import Path

import psycopg

from common.fleet import DEPOTS, ZONE_BBOX, generate_fleet

SCHEMA = Path(__file__).resolve().parent.parent / "db" / "schema.sql"


def connect_with_retry(dsn: str, attempts: int = 30, delay_s: float = 2.0) -> psycopg.Connection:
    """Au premier démarrage, l'image Postgres redémarre après son init : le healthcheck
    peut passer juste avant ce redémarrage. On réessaie au lieu d'échouer."""
    for i in range(attempts):
        try:
            return psycopg.connect(dsn, autocommit=True)
        except psycopg.OperationalError:
            if i == attempts - 1:
                raise
            time.sleep(delay_s)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dsn", default="postgresql://fleet:fleet@localhost:5432/fleet")
    ap.add_argument("--vehicles", type=int, default=30)
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--reset", action="store_true", help="vide les tables avant insertion")
    args = ap.parse_args()

    vehicles, drivers = generate_fleet(args.vehicles, args.seed)
    with connect_with_retry(args.dsn) as conn:
        conn.execute(SCHEMA.read_text(encoding="utf-8"))
        if args.reset:
            conn.execute("TRUNCATE assignments, missions, maintenance_orders, alerts, fault_codes, telemetry, "
                         "drivers, vehicles, zones, depots, agent_log RESTART IDENTITY CASCADE")
        with conn.cursor() as cur:
            for did, d in DEPOTS.items():
                cur.execute(
                    "INSERT INTO depots (id, nom, geom, rayon_m) VALUES (%s, %s, ST_MakePoint(%s, %s)::geography, %s) "
                    "ON CONFLICT (id) DO NOTHING", (did, d["nom"], d["lon"], d["lat"], d["rayon_m"]))
            cur.execute(
                "INSERT INTO zones (id, nom, geom) VALUES ('ZONE-EXPL', 'Zone d''exploitation', "
                "ST_MakeEnvelope(%s, %s, %s, %s, 4326)::geography) ON CONFLICT (id) DO NOTHING", ZONE_BBOX)
            cur.executemany(
                "INSERT INTO vehicles (id, type, modele, capacite_kg, depot_id, km_total, heures_moteur, "
                "intervalle_km, intervalle_h, dernier_entretien_km, dernier_entretien_h) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) ON CONFLICT (id) DO NOTHING",
                [(v.id, v.type, v.modele, v.capacite_kg, v.depot_id, v.km_initial, v.heures_initiales,
                  v.intervalle_km, v.intervalle_h, v.dernier_entretien_km, v.dernier_entretien_h) for v in vehicles])
            # l'agressivité reste cachée : c'est la vérité terrain du futur score de conduite
            cur.executemany(
                "INSERT INTO drivers (id, nom, permis, depot_id) VALUES (%s, %s, %s, %s) ON CONFLICT (id) DO NOTHING",
                [(d.id, d.nom, d.permis, d.depot_id) for d in drivers])
    print(f"Référentiel prêt : {len(DEPOTS)} dépôts, {len(vehicles)} véhicules, {len(drivers)} conducteurs")


if __name__ == "__main__":
    main()
