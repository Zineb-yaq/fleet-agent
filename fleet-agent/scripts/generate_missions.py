"""Génère des missions pour un jour donné (semaine 5).

Répartition par défaut : 60 % camion (livraison dépôt -> client -> dépôt), 25 % chariot (manutention
dans un dépôt), 15 % engin (travail sur chantier). Heures de début entre 6 h et 18 h (heure locale).

    python -m scripts.generate_missions --date 2026-12-08 --n 30
    python -m scripts.generate_missions --n 30 --dry-run      # affiche sans écrire
"""
from __future__ import annotations

import argparse
import math
import random
from datetime import date, datetime, timedelta, timezone

from common.fleet import CHANTIERS, DEPOTS, DESTINATIONS
from services.assignment import VITESSE_APPROCHE_KMH, Mission, haversine_km

UTC_OFFSET_H = 1   # heure locale = UTC + 1


def make_missions(day: date, n: int, seed: int = 0, start_id: int = 1) -> list[Mission]:
    rng = random.Random(seed)
    out = []
    for i in range(n):
        r = rng.random()
        local_h = rng.uniform(6, 18)
        debut = datetime(day.year, day.month, day.day, tzinfo=timezone.utc) + timedelta(hours=local_h - UTC_OFFSET_H)
        debut = debut.replace(second=0, microsecond=0)
        if r < 0.60:
            dep = rng.choice(list(DEPOTS))
            o = (DEPOTS[dep]["lat"], DEPOTS[dep]["lon"])
            d = DESTINATIONS[rng.choice(list(DESTINATIONS))]
            km = haversine_km(o, d)
            duree = int(math.ceil(2 * km / VITESSE_APPROCHE_KMH * 60 + 45))
            out.append(Mission(start_id + i, "camion", o, d, debut, duree, rng.randrange(5000, 24000, 500), dep))
        elif r < 0.85:
            dep = rng.choice(list(DEPOTS))
            o = (DEPOTS[dep]["lat"], DEPOTS[dep]["lon"])
            out.append(Mission(start_id + i, "chariot", o, o, debut, rng.choice([120, 180, 240]),
                               rng.randrange(1000, 2800, 100), dep))
        else:
            c = CHANTIERS[rng.choice(list(CHANTIERS))]
            out.append(Mission(start_id + i, "engin", c, c, debut, rng.choice([240, 360, 480]), 0, None))
    return out


def main() -> None:
    import psycopg
    ap = argparse.ArgumentParser()
    ap.add_argument("--dsn", default="postgresql://fleet:fleet@localhost:5432/fleet")
    ap.add_argument("--date", type=date.fromisoformat, default=None, help="défaut : lendemain du jour flotte")
    ap.add_argument("--n", type=int, default=30)
    ap.add_argument("--seed", type=int, default=0)
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    with psycopg.connect(args.dsn) as conn:
        day = args.date or (conn.execute("SELECT max(ts)::date FROM telemetry").fetchone()[0] + timedelta(days=1))
        missions = make_missions(day, args.n, args.seed)
        if args.dry_run:
            for m in missions:
                print(m)
            return
        with conn.cursor() as cur:
            for m in missions:
                cur.execute("""INSERT INTO missions (origine, destination, debut_prevu, charge_kg, type_vehicule_requis,
                                                     duree_min, depot_id)
                               VALUES (ST_MakePoint(%s, %s)::geography, ST_MakePoint(%s, %s)::geography, %s, %s, %s, %s, %s)""",
                            (m.origine[1], m.origine[0], m.destination[1], m.destination[0], m.debut, m.charge_kg,
                             m.type, m.duree_min, m.depot_id))
        conn.commit()
    print(f"{len(missions)} missions créées pour le {day}")


if __name__ == "__main__":
    main()
