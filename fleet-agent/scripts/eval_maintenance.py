"""Compare deux politiques d'entretien sur un horizon simulé (semaine 3).

- calendrier : chaque type a une période fixe = intervalle / usage moyen du type
  (ce que ferait un plan constructeur calé sur une flotte moyenne)
- usure : entretien dès que l'usure dépasse un seuil (0,9 par défaut)

Les deux politiques partagent la même capacité d'atelier (N véhicules par jour).
L'usage quotidien de chaque véhicule est tiré au hasard parmi ses propres journées
observées en base (bootstrap). Plusieurs graines donnent une moyenne et un écart-type.

    python -m scripts.eval_maintenance --days 180 --runs 20
"""
from __future__ import annotations

import argparse
import random
from statistics import mean, stdev

import pandas as pd
import psycopg

DAILY_SQL = """
SELECT t.vehicle_id, v.type, date_trunc('day', t.ts) AS jour,
       max(t.odometre_km) - min(t.odometre_km) AS km, max(t.heures_moteur) - min(t.heures_moteur) AS h,
       count(*) AS n
FROM telemetry t JOIN vehicles v ON v.id = t.vehicle_id
GROUP BY 1, 2, 3
"""
VEH_SQL = """
SELECT id, type, COALESCE(intervalle_km, intervalle_h) AS intervalle,
       CASE WHEN type = 'camion' THEN (km_total - dernier_entretien_km) / intervalle_km
            ELSE (heures_moteur - dernier_entretien_h) / intervalle_h END AS usure
FROM vehicles
"""


def simulate(policy: str, vehicles: pd.DataFrame, samples: dict, periods: dict, days: int, capacity: int,
             threshold: float, rng: random.Random) -> dict:
    state = {}
    for v in vehicles.itertuples():
        days_since = v.usure * v.intervalle / max(mean(samples[v.id]), 1e-9)
        state[v.id] = {"usure": float(v.usure), "next_cal": periods[v.type] - days_since, "en_atelier": False}
    n_maint, too_early, overdue_days, usure_at_maint, queue_wait = 0, 0, 0, [], 0
    for day in range(days):
        # 1. qui est dû aujourd'hui ?
        due = []
        for v in vehicles.itertuples():
            s = state[v.id]
            if policy == "calendrier" and day >= s["next_cal"]:
                due.append((s["next_cal"], v.id))
            elif policy == "usure" and s["usure"] >= threshold:
                due.append((-s["usure"], v.id))           # le plus usé d'abord
        due.sort()
        served = {vid for _, vid in due[:capacity]}
        queue_wait += max(0, len(due) - capacity)
        # 2. entretien ou usage de la journée
        for v in vehicles.itertuples():
            s = state[v.id]
            if v.id in served:
                n_maint += 1
                usure_at_maint.append(s["usure"])
                too_early += s["usure"] < 0.7
                s["usure"] = 0.0
                s["next_cal"] = day + periods[v.type]
                continue                                   # 1 jour d'immobilisation, pas d'usage
            s["usure"] += rng.choice(samples[v.id]) / v.intervalle
            overdue_days += s["usure"] > 1.0
    return {"entretiens": n_maint, "trop_tot": too_early, "jours_en_retard": overdue_days,
            "usure_moy_entretien": mean(usure_at_maint) if usure_at_maint else 0.0,
            "attente_file": queue_wait}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dsn", default="postgresql://fleet:fleet@localhost:5432/fleet")
    ap.add_argument("--days", type=int, default=180)
    ap.add_argument("--runs", type=int, default=20)
    ap.add_argument("--capacity", type=int, default=3)
    ap.add_argument("--threshold", type=float, default=0.9)
    args = ap.parse_args()

    with psycopg.connect(args.dsn) as conn:
        cur = conn.execute(DAILY_SQL)
        daily = pd.DataFrame(cur.fetchall(), columns=[d.name for d in cur.description])
        cur = conn.execute(VEH_SQL)
        vehicles = pd.DataFrame(cur.fetchall(), columns=[d.name for d in cur.description])
    vehicles["usure"] = vehicles.usure.astype(float).clip(lower=0)
    vehicles["intervalle"] = vehicles.intervalle.astype(float)
    # on garde les journées complètes (au moins 80 % des messages attendus pour ce véhicule)
    daily["usage"] = daily.apply(lambda r: float(r.km if r.type == "camion" else r.h), axis=1)
    daily = daily[daily.n >= 0.8 * daily.groupby("vehicle_id").n.transform("max")]
    samples = daily.groupby("vehicle_id").usage.apply(list).to_dict()
    vehicles = vehicles[vehicles.id.isin(samples)]
    if daily.jour.nunique() < 2:
        raise SystemExit("Il faut au moins 2 jours complets d'historique en base.")

    mean_type = daily.groupby("type").usage.mean()
    periods = {t: round(vehicles[vehicles.type == t].intervalle.iloc[0] / mean_type[t]) for t in mean_type.index}
    print(f"Historique : {daily.jour.nunique()} jours, {len(vehicles)} véhicules")
    print("Période calendrier par type (jours) :", periods)
    print("Usage moyen par jour :", {t: round(u, 1) for t, u in mean_type.items()}, "(km camions, h sinon)")
    cv = daily.groupby("vehicle_id").usage.mean().groupby(vehicles.set_index("id").type).agg(lambda s: s.std() / s.mean())
    print("Dispersion de l'usage entre véhicules (écart-type / moyenne) :", cv.round(2).to_dict())

    rows = []
    for policy in ("calendrier", "usure"):
        res = [simulate(policy, vehicles, samples, periods, args.days, args.capacity, args.threshold,
                        random.Random(seed)) for seed in range(args.runs)]
        row = {"politique": policy}
        for k in res[0]:
            vals = [r[k] for r in res]
            row[k] = f"{mean(vals):.2f} ± {stdev(vals):.2f}" if len(vals) > 1 else f"{vals[0]:.2f}"
        rows.append(row)
    print(f"\n=== {args.days} jours, capacité {args.capacity}/jour, seuil usure {args.threshold}, {args.runs} tirages ===")
    print(pd.DataFrame(rows).set_index("politique").T.to_string())
    print("\nLecture : trop_tot = entretiens faits sous 70 % d'usure (gaspillage), "
          "jours_en_retard = véhicule-jours au-delà de 100 % (risque).")


if __name__ == "__main__":
    main()
