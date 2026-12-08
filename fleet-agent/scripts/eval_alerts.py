"""Évalue les alertes contre la vérité terrain du simulateur.

    python -m scripts.eval_alerts --truth data/sim7d/anomalies_truth.csv

Seules les alertes de la période simulée sont évaluées (lue dans le telemetry.csv
voisin, ou --debut / --fin) : les données temps réel n'ont pas de vérité terrain.

Pour chaque anomalie injectée : détectée ou non, et délai de détection.
Pour chaque alerte : vraie (liée à une anomalie injectée) ou fausse.
"""
from __future__ import annotations

import argparse
from datetime import timedelta
from pathlib import Path

import pandas as pd
import psycopg

# anomalie injectée -> clés d'alerte qui la détectent
MAPPING = {
    "surchauffe": ["surchauffe", "code_defaut:P0217"],
    "batterie": ["tension_basse", "code_defaut:P0562"],
    "rates": ["code_defaut:P0300"],
    "fuite": ["fuite_carburant", "code_defaut:P0087"],
    "perte_gps": ["perte_signal"],
    "sortie_zone": ["sortie_zone"],
}
HORIZON = timedelta(hours=24)


def sim_window(truth_path: Path) -> tuple[pd.Timestamp, pd.Timestamp] | None:
    """Période couverte par la simulation : premier et dernier ts du telemetry.csv
    voisin de la vérité terrain (fichier trié par ts). None si absent."""
    csv = truth_path.parent / "telemetry.csv"
    if not csv.exists():
        return None
    with open(csv, "rb") as f:
        f.readline()  # en-tête
        first = f.readline()
        f.seek(max(0, csv.stat().st_size - 4096))
        last = f.read().splitlines()[-1]
    ts = lambda line: pd.Timestamp(line.split(b",", 1)[0].decode())
    return ts(first), ts(last)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dsn", default="postgresql://fleet:fleet@localhost:5432/fleet")
    ap.add_argument("--truth", type=Path, required=True)
    ap.add_argument("--debut", type=pd.Timestamp, help="début de la période évaluée (défaut : telemetry.csv)")
    ap.add_argument("--fin", type=pd.Timestamp, help="fin de la période évaluée (défaut : telemetry.csv)")
    args = ap.parse_args()

    truth = pd.read_csv(args.truth, parse_dates=["ts_debut"])
    truth = truth[truth.anomalie.isin(MAPPING)].reset_index(drop=True)
    with psycopg.connect(args.dsn) as conn:
        cur = conn.execute("SELECT id, ts, vehicle_id, cle FROM alerts")
        alerts = pd.DataFrame(cur.fetchall(), columns=["id", "ts", "vehicle_id", "cle"])
        cur = conn.execute("SELECT min(ts), max(ts) FROM telemetry")
        lo, hi = cur.fetchone()

    # La vérité terrain ne couvre que la période simulée : les alertes hors de cette
    # période (ex. simulateur temps réel, trous de veille du PC) seraient comptées fausses.
    window = sim_window(args.truth)
    lo, hi = pd.Timestamp(lo), pd.Timestamp(hi)
    if window:
        lo, hi = max(lo, window[0]), min(hi, window[1])
    if args.debut is not None:
        lo = args.debut
    if args.fin is not None:
        hi = args.fin
    n_total = len(alerts)
    alerts = alerts[(alerts.ts >= lo) & (alerts.ts <= hi)].reset_index(drop=True)
    print(f"Période évaluée : {lo} -> {hi} ({len(alerts)} alertes sur {n_total} en base)")
    truth = truth[(truth.ts_debut >= lo) & (truth.ts_debut <= hi)]

    def horizon(row) -> timedelta:
        if row.anomalie == "perte_gps":
            return timedelta(minutes=float(str(row.detail).split()[0]) + 5)
        return HORIZON

    # --- rappel et délai, par anomalie injectée
    rows, matched_alerts = [], set()
    for t in truth.itertuples():
        end = t.ts_debut + horizon(t)
        cand = alerts[(alerts.vehicle_id == t.vehicle_id) & alerts.cle.isin(MAPPING[t.anomalie])
                      & (alerts.ts >= t.ts_debut) & (alerts.ts <= end)]
        matched_alerts.update(cand.id)
        first = cand.ts.min() if len(cand) else None
        by_rule = {}
        for cle in MAPPING[t.anomalie]:
            c = cand[cand.cle == cle]
            by_rule[cle] = (c.ts.min() - t.ts_debut).total_seconds() / 60 if len(c) else None
        rows.append({"anomalie": t.anomalie, "vehicle_id": t.vehicle_id, "detectee": first is not None,
                     "delai_min": (first - t.ts_debut).total_seconds() / 60 if first is not None else None,
                     "duree_min": float(str(t.detail).split()[0]) if t.anomalie == "perte_gps" else None,
                     **{f"delai_{k}": v for k, v in by_rule.items()}})
    res = pd.DataFrame(rows)

    print("\n=== Rappel par anomalie injectée ===")
    summary = res.groupby("anomalie").agg(injectees=("detectee", "size"), detectees=("detectee", "sum"),
                                          delai_median_min=("delai_min", "median")).round(1)
    summary["rappel"] = (summary.detectees / summary.injectees).round(2)
    print(summary.to_string())

    gps = res[res.anomalie == "perte_gps"]
    if len(gps):
        longues = gps[gps.duree_min >= 2]
        print(f"\nPertes GPS de 2 min ou plus : rappel {longues.detectee.mean():.2f} sur {len(longues)}"
              f" (les pertes plus courtes sont sous le seuil de la règle, par conception)")

    sur = res[res.anomalie == "surchauffe"].dropna(subset=["delai_surchauffe", "delai_code_defaut:P0217"])
    if len(sur):
        gain = (sur["delai_code_defaut:P0217"] - sur["delai_surchauffe"]).median()
        print(f"\nSurchauffe : la règle précède le code P0217 de {gain:.1f} min (médiane, {len(sur)} cas)")
    bat = res[res.anomalie == "batterie"].dropna(subset=["delai_tension_basse", "delai_code_defaut:P0562"])
    if len(bat):
        gain = (bat["delai_code_defaut:P0562"] - bat["delai_tension_basse"]).median()
        print(f"Batterie : la règle précède le code P0562 de {gain:.1f} min (médiane, {len(bat)} cas)")

    print("\n=== Précision par type d'alerte ===")
    alerts["vraie"] = alerts.id.isin(matched_alerts)
    alerts["regle"] = alerts.cle.str.replace(r"^code_defaut:.*", "code_defaut", regex=True)
    prec = alerts.groupby("regle").agg(alertes=("vraie", "size"), vraies=("vraie", "sum"))
    prec["precision"] = (prec.vraies / prec.alertes).round(2)
    print(prec.to_string())
    print(f"\nTotal : {len(alerts)} alertes, précision globale {alerts.vraie.mean():.2f}, "
          f"rappel global {res.detectee.mean():.2f}")


if __name__ == "__main__":
    main()
