"""Compare CP-SAT et la baseline gloutonne sur des instances générées (semaine 5).

Aucune base de données nécessaire : flotte et missions sont générées en mémoire, avec les mêmes
règles que le simulateur. Les véhicules démarrent à leur dépôt (ou chantier pour les engins).

    python -m scripts.eval_assignment --vehicles 30 50 --missions 10 30 60 --seeds 5
"""
from __future__ import annotations

import argparse
import random
from datetime import date
from statistics import mean

import pandas as pd

from common.fleet import CHANTIERS, DEPOTS, generate_fleet
from scripts.generate_missions import make_missions
from services.assignment import Vehicle, evaluate, solve_cpsat, solve_greedy, verify


def make_vehicles(n: int, seed: int) -> list[Vehicle]:
    specs, drivers = generate_fleet(n, 42)
    rng = random.Random(seed)
    chantiers = list(CHANTIERS.values())
    out = []
    for i, (s, d) in enumerate(zip(specs, drivers)):
        lat, lon = (DEPOTS[s.depot_id]["lat"], DEPOTS[s.depot_id]["lon"]) if s.type != "engin" else chantiers[i % 2]
        out.append(Vehicle(s.id, s.type, s.capacite_kg, s.depot_id, lat, lon, rng.uniform(0, 0.95), d.id))
    return out


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--vehicles", type=int, nargs="+", default=[30, 50])
    ap.add_argument("--missions", type=int, nargs="+", default=[10, 30, 60])
    ap.add_argument("--seeds", type=int, default=5)
    ap.add_argument("--time-limit", type=float, default=10.0)
    args = ap.parse_args()

    rows = []
    for nv in args.vehicles:
        for nm in args.missions:
            res = {"glouton_non_aff": [], "cpsat_non_aff": [], "glouton_km": [], "cpsat_km": [], "temps_s": [],
                   "violations": [], "optimal": []}
            for seed in range(args.seeds):
                vehicles = make_vehicles(nv, seed)
                missions = make_missions(date(2026, 12, 8), nm, seed)
                g = solve_greedy(vehicles, missions)
                c, info = solve_cpsat(vehicles, missions, args.time_limit)
                eg, ec = evaluate(vehicles, missions, g), evaluate(vehicles, missions, c)
                res["glouton_non_aff"].append(eg["non_affectees"])
                res["cpsat_non_aff"].append(ec["non_affectees"])
                res["glouton_km"].append(eg["km_a_vide"] / max(eg["affectees"], 1))
                res["cpsat_km"].append(ec["km_a_vide"] / max(ec["affectees"], 1))
                res["temps_s"].append(info["temps_s"])
                res["violations"].append(len(verify(vehicles, missions, c)) + len(verify(vehicles, missions, g)))
                res["optimal"].append(info["statut"] == "OPTIMAL")
            gk, ck = mean(res["glouton_km"]), mean(res["cpsat_km"])
            rows.append({"véhicules": nv, "missions": nm,
                         "non affectées glouton": mean(res["glouton_non_aff"]),
                         "non affectées CP-SAT": mean(res["cpsat_non_aff"]),
                         "km à vide / mission glouton": round(gk, 2), "km à vide / mission CP-SAT": round(ck, 2),
                         "temps CP-SAT max (s)": max(res["temps_s"]),
                         "optimal": f"{sum(res['optimal'])}/{args.seeds}",
                         "violations": sum(res["violations"])})
    print(pd.DataFrame(rows).to_string(index=False))
    print("\nMoyennes sur", args.seeds, "tirages. Une mission non affectée compte avant tout km à vide dans l'objectif CP-SAT.")


if __name__ == "__main__":
    main()
