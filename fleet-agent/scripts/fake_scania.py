"""Faux jeu au format SCANIA Component X, pour tester le pipeline avant d'avoir les vraies données.

Les résultats obtenus sur ce faux jeu n'ont AUCUNE valeur. Il sert seulement à vérifier que
scripts/scania_model.py tourne de bout en bout.

    python -m scripts.fake_scania --out data/scania_fake
    python -m scripts.scania_model --data-dir data/scania_fake
"""
from __future__ import annotations

import argparse
from pathlib import Path

import numpy as np
import pandas as pd

from scripts.scania_model import COMPTEURS, HISTOS, classe


def make(n: int, rng: np.random.Generator, with_tte: bool) -> tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    rows, meta = [], []
    for vid in range(n):
        length = int(rng.integers(60, 300))
        repair = rng.random() < 0.1
        steps = np.sort(rng.choice(np.arange(1, length), size=min(length - 1, int(rng.integers(10, 50))), replace=False))
        for t in steps:
            usure = (t / length) if repair else 0.3 * t / length
            r = {"vehicle_id": vid, "time_step": float(t)}
            for c in COMPTEURS:
                r[c] = t * rng.uniform(5, 6) * (1 + usure)
            for h, nb in HISTOS.items():
                w = np.exp(-np.arange(nb) / (2 + 6 * usure))
                for i in range(nb):
                    r[f"{h}_{i}"] = t * w[i] * rng.uniform(0.8, 1.2)
            rows.append(r)
        meta.append((vid, length, int(repair), steps[-1]))
    ro = pd.DataFrame(rows)
    specs = pd.DataFrame({"vehicle_id": range(n), **{f"Spec_{k}": [f"Cat{rng.integers(0, 5)}" for _ in range(n)] for k in range(8)}})
    if with_tte:
        lab = pd.DataFrame([(v, l, r) for v, l, r, _ in meta], columns=["vehicle_id", "length_of_study_time_step", "in_study_repair"])
    else:
        restant = np.array([(l - last) if r else l + 100 - last for _, l, r, last in meta])
        lab = pd.DataFrame({"vehicle_id": range(n), "class_label": classe(restant)})
    return ro, lab, specs


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", type=Path, default=Path("data/scania_fake"))
    ap.add_argument("--n", type=int, default=1500)
    args = ap.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)
    rng = np.random.default_rng(0)
    ro, tte, sp = make(args.n, rng, True)
    ro.to_csv(args.out / "train_operational_readouts.csv", index=False)
    tte.to_csv(args.out / "train_tte.csv", index=False)
    sp.to_csv(args.out / "train_specifications.csv", index=False)
    ro, lab, sp = make(args.n // 3, rng, False)
    ro.to_csv(args.out / "validation_operational_readouts.csv", index=False)
    lab.to_csv(args.out / "validation_labels.csv", index=False)
    sp.to_csv(args.out / "validation_specifications.csv", index=False)
    print(f"Faux jeu SCANIA écrit dans {args.out}")


if __name__ == "__main__":
    main()
