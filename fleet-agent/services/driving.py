"""Score de conduite et surconsommation (semaine 4).

Indicateurs par conducteur sur une fenêtre glissante (7 jours simulés par défaut) :
  - freinages brusques (accel < -3,5 m/s²) et accélérations brusques (> 2,5 m/s²), pour 100 km
  - part du temps de roulage au-dessus de la limite du type
  - surconsommation : consommation réelle / consommation attendue - 1
    (modèle par type de véhicule, prédiction croisée par véhicule pour éviter le surapprentissage)
  - ralenti moteur : affiché, hors score (le simulateur ne le lie pas au conducteur)

Score sur 100, relatif au type : chaque indicateur devient un rang centile parmi les conducteurs
du même type, puis moyenne pondérée. Un indicateur sans variance dans un type est ignoré.

    python -m services.driving --once
    python -m services.driving --once --validate      # compare à l'agressivité cachée du simulateur
"""
from __future__ import annotations

import argparse
import json
import logging
import time
from datetime import timedelta

import numpy as np
import pandas as pd
import psycopg
from sklearn.ensemble import HistGradientBoostingRegressor
from sklearn.model_selection import GroupKFold

log = logging.getLogger("driving")

LIMITE_VITESSE = {"camion": 90, "chariot": 14, "engin": 30}
POIDS = {"freinages_100km": 0.35, "accelerations_100km": 0.15, "exces_pct": 0.25, "surconso_pct": 0.25}

EVENTS_SQL = """
SELECT t.driver_id, v.type,
       count(*) FILTER (WHERE t.accel_ms2 < -3.5) AS freinages,
       count(*) FILTER (WHERE t.accel_ms2 > 2.5) AS accelerations,
       count(*) FILTER (WHERE t.vitesse_kmh > CASE v.type WHEN 'camion' THEN 90 WHEN 'chariot' THEN 14 ELSE 30 END)
           AS exces_msgs,
       count(*) FILTER (WHERE t.vitesse_kmh > 3) AS roulage_msgs,
       count(*) FILTER (WHERE t.regime_rpm > 0 AND t.vitesse_kmh < 3) AS ralenti_msgs,
       count(*) FILTER (WHERE t.regime_rpm > 0) AS moteur_msgs,
       max(t.odometre_km) - min(t.odometre_km) AS km,
       max(t.heures_moteur) - min(t.heures_moteur) AS heures
FROM telemetry t JOIN vehicles v ON v.id = t.vehicle_id
WHERE t.ts > %(t0)s AND t.ts <= %(t1)s AND t.driver_id IS NOT NULL
GROUP BY 1, 2
"""
CONSO_SQL = """
SELECT t.driver_id, t.vehicle_id, v.type, t.vitesse_kmh, t.regime_rpm, t.accel_ms2, t.conso_lh
FROM telemetry t JOIN vehicles v ON v.id = t.vehicle_id
WHERE t.ts > %(t0)s AND t.ts <= %(t1)s AND t.regime_rpm > 0 AND t.statut <> 'en_panne'
"""


def overconsumption(conso: pd.DataFrame) -> pd.Series:
    """Surconsommation par conducteur, en fraction de la consommation attendue."""
    feats = ["vitesse_kmh", "regime_rpm", "accel_ms2"]
    out = []
    for vtype, d in conso.groupby("type"):
        d = d.copy()
        d["pred"] = np.nan
        n_groups = d.vehicle_id.nunique()
        if n_groups < 2:
            continue
        # chaque véhicule est prédit par un modèle qui ne l'a jamais vu
        for tr, te in GroupKFold(n_splits=min(5, n_groups)).split(d, groups=d.vehicle_id):
            m = HistGradientBoostingRegressor(max_iter=100, random_state=0)
            m.fit(d.iloc[tr][feats], d.iloc[tr].conso_lh)
            d.iloc[te, d.columns.get_loc("pred")] = m.predict(d.iloc[te][feats])
        g = d.groupby("driver_id")[["conso_lh", "pred"]].sum()
        out.append(g.conso_lh / g.pred.clip(lower=1e-6) - 1)
    return pd.concat(out) if out else pd.Series(dtype=float)


def compute_scores(conn, days: float = 7.0) -> pd.DataFrame:
    t1 = conn.execute("SELECT max(ts) FROM telemetry").fetchone()[0]
    if t1 is None:
        return pd.DataFrame()
    params = {"t0": t1 - timedelta(days=days), "t1": t1}
    cur = conn.execute(EVENTS_SQL, params)
    ev = pd.DataFrame(cur.fetchall(), columns=[c.name for c in cur.description])
    cur = conn.execute(CONSO_SQL, params)
    conso = pd.DataFrame(cur.fetchall(), columns=[c.name for c in cur.description])
    for c in ["km", "heures"]:
        ev[c] = ev[c].astype(float)

    ev["freinages_100km"] = ev.freinages / ev.km.clip(lower=1) * 100
    ev["accelerations_100km"] = ev.accelerations / ev.km.clip(lower=1) * 100
    ev["exces_pct"] = ev.exces_msgs / ev.roulage_msgs.clip(lower=1)
    ev["ralenti_pct"] = ev.ralenti_msgs / ev.moteur_msgs.clip(lower=1)
    ev["surconso_pct"] = ev.driver_id.map(overconsumption(conso)).fillna(0.0)

    # rangs centiles par type, puis moyenne pondérée des indicateurs qui varient dans ce type
    scores = []
    for vtype, d in ev.groupby("type"):
        d = d.copy()
        total_w, penalty = 0.0, 0.0
        used = []
        for ind, w in POIDS.items():
            if d[ind].nunique() <= 1:
                continue
            penalty = penalty + w * d[ind].rank(pct=True)
            total_w += w
            used.append(ind)
        d["score"] = 100 * (1 - penalty / total_w) if total_w else 50.0
        d["indicateurs"] = ", ".join(used)
        scores.append(d)
    res = pd.concat(scores)
    res["score"] = res.score.round(1)
    res.attrs["fenetre"] = (params["t0"], t1)
    return res


def save(conn, res: pd.DataFrame) -> None:
    cols = ["freinages_100km", "accelerations_100km", "exces_pct", "ralenti_pct", "surconso_pct"]
    with conn.cursor() as cur:
        for r in res.itertuples():
            details = {c: round(float(getattr(r, c)), 4) for c in cols}
            details["indicateurs_du_score"] = r.indicateurs
            cur.execute("UPDATE drivers SET score_conduite = %s, details_conduite = %s WHERE id = %s",
                        (float(r.score), json.dumps(details), r.driver_id))
    conn.commit()


def validate(res: pd.DataFrame, n_vehicles: int, seed: int) -> None:
    from common.fleet import generate_fleet
    _, drivers = generate_fleet(n_vehicles, seed)
    truth = pd.Series({d.id: d.agressivite for d in drivers}, name="agressivite")
    df = res.set_index("driver_id").join(truth, how="inner")
    print("\n=== Corrélation de Spearman avec l'agressivité cachée ===")
    print("(négative attendue pour le score : plus l'agressivité monte, plus le score baisse)")
    rows = []
    for vtype, d in [("tous", df)] + list(df.groupby("type")):
        row = {"type": vtype, "n": len(d), "score": d.score.corr(d.agressivite, method="spearman")}
        for ind in POIDS:
            row[ind] = d[ind].corr(d.agressivite, method="spearman") if d[ind].nunique() > 1 else np.nan
        rows.append(row)
    print(pd.DataFrame(rows).set_index("type").round(2).to_string())


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dsn", default="postgresql://fleet:fleet@localhost:5432/fleet")
    ap.add_argument("--days", type=float, default=7.0)
    ap.add_argument("--interval-s", type=float, default=600.0)
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--validate", action="store_true")
    ap.add_argument("--seed", type=int, default=42, help="graine de la flotte, pour --validate")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    with psycopg.connect(args.dsn) as conn:
        while True:
            res = compute_scores(conn, args.days)
            if res.empty:
                log.warning("Pas de télémétrie.")
            else:
                save(conn, res)
                log.info("Scores mis à jour pour %d conducteurs (fenêtre %s à %s)", len(res), *res.attrs["fenetre"])
                if args.validate:
                    n = conn.execute("SELECT count(*) FROM vehicles").fetchone()[0]
                    validate(res, n, args.seed)
            if args.once:
                return
            time.sleep(args.interval_s)


if __name__ == "__main__":
    main()
