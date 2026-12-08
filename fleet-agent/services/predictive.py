"""Risque de panne sur la flotte simulée (semaine 6, volet B).

Cible : panne bloquante dans les 24 h simulées (vérité terrain : anomalies_truth.csv du simulateur).
Variables horaires par véhicule : température (p90 moteur en marche), tension minimale moteur en marche
et arrêté, leurs pentes sur 3 h, codes défaut sur 24 h, usure.
Découpage temporel : entraînement sur les premiers jours, test sur les derniers, jamais de mélange.
Baseline : les règles de la semaine 2 (alerte surchauffe ou tension ouverte = panne prédite).

    python -m services.predictive train --truth data/sim10d/anomalies_truth.csv
    python -m services.predictive score            # boucle : risque par véhicule + ordres prédictifs
"""
from __future__ import annotations

import argparse
import json
import logging
import time
from datetime import timedelta
from pathlib import Path

import joblib
import numpy as np
import pandas as pd
import psycopg
from sklearn.ensemble import HistGradientBoostingClassifier
from sklearn.metrics import average_precision_score, precision_score, recall_score

log = logging.getLogger("predictive")
MODEL_PATH = Path(__file__).resolve().parent.parent / "models" / "risque_panne.joblib"
HORIZON_H = 24
SEUIL_ORDRE = 0.5

HOURLY_SQL = """
SELECT t.vehicle_id, v.type, date_trunc('hour', t.ts) AS heure,
       percentile_cont(0.9) WITHIN GROUP (ORDER BY t.temp_moteur_c) FILTER (WHERE t.regime_rpm > 0) AS temp_p90,
       min(t.tension_v) FILTER (WHERE t.regime_rpm > 0) AS tension_min_on,
       percentile_cont(0.1) WITHIN GROUP (ORDER BY t.tension_v) FILTER (WHERE t.regime_rpm = 0) AS tension_p10_off,
       avg((t.regime_rpm > 0)::int) AS moteur_on,
       max((t.statut = 'en_panne')::int) AS en_panne,
       max((t.statut = 'en_entretien')::int) AS en_entretien
FROM telemetry t JOIN vehicles v ON v.id = t.vehicle_id
WHERE t.ts > %(t0)s AND t.ts <= %(t1)s
GROUP BY 1, 2, 3
"""
DTC_SQL = """
SELECT vehicle_id, date_trunc('hour', ts) AS heure, count(*) AS dtc
FROM fault_codes WHERE severite IN ('warning', 'critique') AND ts > %(t0)s AND ts <= %(t1)s GROUP BY 1, 2
"""
NOMINAL = {"camion": (24.6, 27.8), "chariot": (12.6, 13.9), "engin": (12.6, 13.9)}   # (arrêté, en marche)
FEATS = ["temp_p90", "temp_pente_3h", "tension_on_ecart", "tension_off_ecart", "tension_on_pente_3h",
         "tension_off_pente_3h", "dtc_24h", "moteur_on", "camion"]


def hourly_features(conn, t0, t1) -> pd.DataFrame:
    p = {"t0": t0, "t1": t1}
    cur = conn.execute(HOURLY_SQL, p)
    df = pd.DataFrame(cur.fetchall(), columns=[c.name for c in cur.description])
    cur = conn.execute(DTC_SQL, p)
    dtc = pd.DataFrame(cur.fetchall(), columns=[c.name for c in cur.description])
    df = df.merge(dtc, on=["vehicle_id", "heure"], how="left").fillna({"dtc": 0})
    for c in ["temp_p90", "tension_min_on", "tension_p10_off", "moteur_on"]:
        df[c] = df[c].astype(float)
    # tension rapportée au nominal du circuit (24 V ou 12 V)
    df["tension_on_ecart"] = df.tension_min_on - df.type.map(lambda t: NOMINAL[t][1])
    df["tension_off_ecart"] = df.tension_p10_off - df.type.map(lambda t: NOMINAL[t][0])
    df["camion"] = (df.type == "camion").astype(int)
    df = df.sort_values(["vehicle_id", "heure"])
    g = df.groupby("vehicle_id")
    for src, dst in [("temp_p90", "temp_pente_3h"), ("tension_on_ecart", "tension_on_pente_3h"),
                     ("tension_off_ecart", "tension_off_pente_3h")]:
        filled = g[src].ffill()
        df[dst] = filled - filled.groupby(df.vehicle_id).shift(3)
    df["dtc_24h"] = g.dtc.transform(lambda s: s.rolling(24, min_periods=1).sum())
    return df


def label(df: pd.DataFrame, truth: pd.DataFrame, horizon_h: int = HORIZON_H) -> pd.DataFrame:
    pannes = truth[truth.anomalie == "panne_bloquante"][["vehicle_id", "ts_debut"]]
    df = df.copy()
    df["fin_heure"] = df.heure + timedelta(hours=1)
    df["y"] = 0
    for vid, grp in pannes.groupby("vehicle_id"):
        idx = df.index[df.vehicle_id == vid]
        fin = df.loc[idx, "fin_heure"]
        for ts in grp.ts_debut:
            delta = ((ts - fin) / pd.Timedelta(hours=1)).to_numpy(dtype=float)
            df.loc[idx[(delta > 0) & (delta <= horizon_h)], "y"] = 1
    return df


def baseline_flags(conn, df: pd.DataFrame) -> pd.Series:
    """1 si une alerte surchauffe ou tension basse était ouverte à la fin de l'heure (règles semaine 2).

    Seules les alertes d'état comptent : elles se ferment d'elles-mêmes quand la mesure redevient normale.
    Les alertes de code défaut restent ouvertes jusqu'à l'acquittement et fausseraient la comparaison."""
    cur = conn.execute("""SELECT vehicle_id, ts, resolue_le FROM alerts WHERE type IN ('surchauffe', 'tension_basse')""")
    al = pd.DataFrame(cur.fetchall(), columns=["vehicle_id", "ts", "resolue_le"])
    flags = pd.Series(0, index=df.index)
    for vid, grp in al.groupby("vehicle_id"):
        idx = df.index[df.vehicle_id == vid]
        fin = df.loc[idx, "fin_heure"]
        on = np.zeros(len(idx), dtype=bool)
        for a in grp.itertuples():
            end = a.resolue_le if pd.notna(a.resolue_le) else pd.Timestamp.max.tz_localize("UTC")
            on |= ((fin >= a.ts) & (fin < end)).to_numpy()
        flags.loc[idx] = on.astype(int)
    return flags


def lead_times(test: pd.DataFrame, pred_col: str, truth: pd.DataFrame, horizon_h: int = HORIZON_H) -> tuple[float, float]:
    """Part des pannes anticipées et avance médiane (h) entre la première alerte et la panne."""
    pannes = truth[(truth.anomalie == "panne_bloquante") & (truth.ts_debut > test.heure.min() + timedelta(hours=horizon_h))
                   & (truth.ts_debut <= test.fin_heure.max())]
    leads = []
    for p in pannes.itertuples():
        w = test[(test.vehicle_id == p.vehicle_id) & (test.fin_heure < p.ts_debut)
                 & (test.fin_heure >= p.ts_debut - timedelta(hours=horizon_h)) & (test[pred_col] == 1)]
        if len(w):
            leads.append((p.ts_debut - w.fin_heure.min()).total_seconds() / 3600)
    return (len(leads) / len(pannes) if len(pannes) else float("nan"),
            float(np.median(leads)) if leads else float("nan"))


def train(conn, truth_path: Path, train_frac: float, horizon_h: int = HORIZON_H) -> None:
    truth = pd.read_csv(truth_path, parse_dates=["ts_debut"])
    t0, t1 = conn.execute("SELECT min(ts), max(ts) FROM telemetry").fetchone()
    df = label(hourly_features(conn, t0, t1), truth, horizon_h)
    print(f"Horizon de prédiction : panne dans les {horizon_h} h")
    df["base"] = baseline_flags(conn, df)
    df = df[(df.en_panne == 0) & (df.en_entretien == 0)]        # on prédit avant la panne, pas pendant
    cut = df.heure.min() + (df.heure.max() - df.heure.min()) * train_frac
    tr, te = df[df.heure < cut], df[df.heure >= cut].copy()
    print(f"Entraînement : {tr.heure.min():%d/%m} au {cut:%d/%m %Hh}, {len(tr)} heures-véhicule, {int(tr.y.sum())} positives")
    print(f"Test : jusqu'au {te.heure.max():%d/%m %Hh}, {len(te)} heures-véhicule, {int(te.y.sum())} positives")

    model = HistGradientBoostingClassifier(max_iter=200, learning_rate=0.05, class_weight="balanced", random_state=0)
    model.fit(tr[FEATS], tr.y)
    te["proba"] = model.predict_proba(te[FEATS])[:, 1]
    te["pred"] = (te.proba >= SEUIL_ORDRE).astype(int)

    print("\n=== Test (période jamais vue) ===")
    print(f"{'Méthode':<34}{'AUC-PR':>8}{'Précision':>11}{'Rappel':>8}{'Pannes anticipées':>19}{'Avance médiane':>16}")
    for name, col, score in [("Règles semaine 2 (baseline)", "base", te.base), ("Modèle (seuil 0,5)", "pred", te.proba)]:
        share, lead = lead_times(te, col, truth, horizon_h)
        print(f"{name:<34}{average_precision_score(te.y, score):>8.2f}{precision_score(te.y, te[col], zero_division=0):>11.2f}"
              f"{recall_score(te.y, te[col]):>8.2f}{share:>18.0%}{lead:>15.1f} h")
    print(f"\nPart de positifs dans le test : {te.y.mean():.1%} (AUC-PR d'un tirage au hasard)")

    model.fit(df[FEATS], df.y)                                   # modèle final sur toute la période
    MODEL_PATH.parent.mkdir(exist_ok=True)
    joblib.dump({"model": model, "feats": FEATS}, MODEL_PATH)
    print(f"Modèle enregistré : {MODEL_PATH}")


def score_once(conn) -> dict:
    if not MODEL_PATH.exists():
        return {"erreur": "modèle absent, lancez d'abord : python -m services.predictive train"}
    bundle = joblib.load(MODEL_PATH)
    t1 = conn.execute("SELECT max(ts) FROM telemetry").fetchone()[0]
    df = hourly_features(conn, t1 - timedelta(hours=30), t1)
    last = df.groupby("vehicle_id").tail(1).copy()
    last["risque"] = bundle["model"].predict_proba(last[bundle["feats"]])[:, 1]
    created = 0
    with conn.cursor() as cur:
        for r in last.itertuples():
            cur.execute("UPDATE vehicles SET risque_panne = %s WHERE id = %s", (float(r.risque), r.vehicle_id))
            if r.risque >= SEUIL_ORDRE and r.en_panne == 0 and r.en_entretien == 0:
                cur.execute("""SELECT 1 FROM maintenance_orders WHERE vehicle_id = %s
                               AND statut IN ('propose', 'planifie', 'en_cours')""", (r.vehicle_id,))
                if cur.fetchone() is None:
                    cur.execute("""INSERT INTO maintenance_orders (vehicle_id, type, motif, date_prevue, statut)
                                   VALUES (%s, 'predictif', %s, %s, 'propose')""",
                                (r.vehicle_id, f"Risque de panne : {r.risque:.0%}", t1.date()))
                    created += 1
    conn.commit()
    return {"vehicules": len(last), "risque_max": round(float(last.risque.max()), 2), "ordres_predictifs": created}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("action", choices=["train", "score"])
    ap.add_argument("--dsn", default="postgresql://fleet:fleet@localhost:5432/fleet")
    ap.add_argument("--truth", type=Path, default=Path("data/sim/anomalies_truth.csv"))
    ap.add_argument("--train-frac", type=float, default=0.7)
    ap.add_argument("--horizon", type=int, default=HORIZON_H, help="heures avant la panne")
    ap.add_argument("--interval-s", type=float, default=300.0)
    ap.add_argument("--once", action="store_true")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    with psycopg.connect(args.dsn) as conn:
        if args.action == "train":
            train(conn, args.truth, args.train_frac, args.horizon)
            return
        while True:
            log.info("Risque de panne : %s", score_once(conn))
            if args.once:
                return
            time.sleep(args.interval_s)


if __name__ == "__main__":
    main()
