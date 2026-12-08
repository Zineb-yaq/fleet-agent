"""Maintenance prédictive sur SCANIA Component X (semaine 6, volet A, données réelles).

Données : https://doi.org/10.5878/jvb5-d390 (catalogue SND), article : https://arxiv.org/abs/2401.15199
Placez les CSV dans data/scania/ :
  train_operational_readouts.csv, train_tte.csv, train_specifications.csv,
  validation_operational_readouts.csv, validation_labels.csv, validation_specifications.csv
  (et test_* pour l'évaluation finale, à lancer une seule fois avec --test)

Classes (temps avant panne du dernier relevé, en pas de temps) : 0 > 48, 1 : 48-24, 2 : 24-12, 3 : 12-6, 4 : 6-0.
Métrique : coût total avec la matrice de l'article (fausse alarme 7 à 10, panne ratée 200 à 500).

    python -m scripts.scania_model --data-dir data/scania
"""
from __future__ import annotations

import argparse
import re
from pathlib import Path

import numpy as np
import pandas as pd
from sklearn.ensemble import HistGradientBoostingClassifier

# COUT[classe réelle, classe prédite], article SCANIA Component X
COUT = np.array([[0, 7, 8, 9, 10],
                 [200, 0, 7, 8, 9],
                 [300, 200, 0, 7, 8],
                 [400, 300, 200, 0, 7],
                 [500, 400, 300, 200, 0]])
COMPTEURS = ["171_0", "666_0", "427_0", "837_0", "309_0", "835_0", "370_0", "100_0"]
HISTOS = {"167": 10, "272": 10, "291": 11, "158": 10, "459": 20, "397": 36}


def classe(temps_restant: np.ndarray) -> np.ndarray:
    return np.select([temps_restant > 48, temps_restant > 24, temps_restant > 12, temps_restant > 6], [0, 1, 2, 3], 4)


def find(data_dir: Path, split: str, kind: str) -> Path:
    cands = sorted(data_dir.glob(f"{split}_{kind}*.csv"))
    if not cands:
        raise SystemExit(f"Fichier {split}_{kind}*.csv introuvable dans {data_dir}")
    return cands[0]


def features(ro: pd.DataFrame) -> pd.DataFrame:
    """Une ligne par relevé : valeurs brutes, pentes des compteurs, résumé des histogrammes."""
    ro = ro.sort_values(["vehicle_id", "time_step"]).copy()
    g = ro.groupby("vehicle_id")
    dt = g.time_step.diff().replace(0, np.nan)
    out = ro[["vehicle_id", "time_step"]].copy()
    for c in COMPTEURS:
        if c in ro:
            out[c] = ro[c]
            out[f"{c}_pente"] = g[c].diff() / dt              # variation par pas de temps
    for h, nb in HISTOS.items():
        cols = [f"{h}_{i}" for i in range(nb) if f"{h}_{i}" in ro]
        if not cols:
            continue
        m = ro[cols].to_numpy(dtype=float)
        tot = np.nansum(m, axis=1)
        out[f"{h}_total"] = tot
        out[f"{h}_moy_bin"] = np.nansum(m * np.arange(len(cols)), axis=1) / np.where(tot > 0, tot, np.nan)
        out[f"{h}_haut"] = np.nansum(m[:, len(cols) // 2:], axis=1) / np.where(tot > 0, tot, np.nan)
        out[f"{h}_total_pente"] = pd.Series(tot, index=ro.index).groupby(ro.vehicle_id).diff() / dt
    out["nb_releves"] = g.cumcount() + 1
    return out


def add_specs(df: pd.DataFrame, specs: pd.DataFrame) -> pd.DataFrame:
    specs = specs.copy()
    for c in [c for c in specs.columns if c.lower().startswith("spec")]:
        specs[c] = specs[c].astype(str).str.extract(r"(\d+)", expand=False).astype(float)
    return df.merge(specs, on="vehicle_id", how="left")


def train_set(data_dir: Path, last_k: int) -> pd.DataFrame:
    ro = pd.read_csv(find(data_dir, "train", "operational_readouts"))
    tte = pd.read_csv(find(data_dir, "train", "tte"))
    specs = pd.read_csv(find(data_dir, "train", "specifications"))
    f = features(ro).merge(tte, on="vehicle_id")
    restant = f.length_of_study_time_step - f.time_step
    f["y"] = classe(restant.to_numpy())
    # camion non réparé : on ne sait pas quand il tombera en panne, seule la classe 0 est certaine
    f = f[(f.in_study_repair == 1) | (restant > 48)]
    f = f.groupby("vehicle_id").tail(last_k)                # les derniers relevés, les plus informatifs
    return add_specs(f.drop(columns=["length_of_study_time_step", "in_study_repair"]), specs)


def eval_set(data_dir: Path, split: str) -> pd.DataFrame:
    ro = pd.read_csv(find(data_dir, split, "operational_readouts"))
    labels = pd.read_csv(find(data_dir, split, "labels"))
    specs = pd.read_csv(find(data_dir, split, "specification"))
    label_col = next(c for c in labels.columns if c != "vehicle_id")
    f = features(ro).groupby("vehicle_id").tail(1)          # dernier relevé de chaque camion
    f = f.merge(labels.rename(columns={label_col: "y"}), on="vehicle_id")
    return add_specs(f, specs)


def cost(y: np.ndarray, pred: np.ndarray) -> int:
    return int(COUT[y, pred].sum())


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--data-dir", type=Path, default=Path("data/scania"))
    ap.add_argument("--last-k", type=int, default=20, help="relevés gardés par camion pour l'entraînement")
    ap.add_argument("--test", action="store_true", help="évaluation finale sur le test (une seule fois)")
    args = ap.parse_args()

    tr = train_set(args.data_dir, args.last_k)
    split = "test" if args.test else "validation"
    ev = eval_set(args.data_dir, split)
    feats = [c for c in tr.columns if c not in ("vehicle_id", "y", "time_step")]
    print(f"Train : {tr.vehicle_id.nunique()} camions, {len(tr)} relevés, classes {np.bincount(tr.y, minlength=5)}")
    print(f"{split} : {len(ev)} camions, classes {np.bincount(ev.y, minlength=5)}")

    model = HistGradientBoostingClassifier(max_iter=300, learning_rate=0.05, class_weight="balanced", random_state=0)
    model.fit(tr[feats], tr.y)
    proba = np.zeros((len(ev), 5))
    proba[:, model.classes_] = model.predict_proba(ev[feats])
    y = ev.y.to_numpy()

    pred_argmax = proba.argmax(axis=1)
    pred_cost = (proba @ COUT).argmin(axis=1)               # classe qui minimise le coût attendu
    rows = [("Toujours 0 (ne jamais alerter)", np.zeros_like(y)),
            ("Toujours 4 (toujours alerter)", np.full_like(y, 4)),
            ("Modèle, classe la plus probable", pred_argmax),
            ("Modèle, décision à coût minimal", pred_cost)]
    print(f"\n=== Coût total sur {split} (plus bas = mieux) ===")
    for name, p in rows:
        print(f"{name:<36}{cost(y, p):>10,}".replace(",", "\u202f"))
    print("\nMatrice de confusion (décision à coût minimal), lignes = réel, colonnes = prédit :")
    print(pd.crosstab(pd.Series(y, name="réel"), pd.Series(pred_cost, name="prédit")).to_string())


if __name__ == "__main__":
    main()
