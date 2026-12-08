"""Modèle de consommation sur VED (semaine 4, preuve de méthode sur données réelles).

VED : 383 véhicules particuliers, Ann Arbor (Michigan), boîtiers OBD-II, 2017-2018.
Téléchargement : https://github.com/gsoh/VED (Data/VED_DynamicData_Part1.7z, Data/VED_Static_Data_ICE&HEV.xlsx)

Le débit de carburant est rarement fourni (environ 0,3 % des données thermiques, article VED, tableau II).
On suit l'algorithme 1 de l'article : Fuel Rate s'il existe, sinon
    carburant (g/s) = MAF x (1 + STFT/100 + LTFT/100) / 14,08
converti en L/h avec une masse volumique d'essence de 745 g/L (hypothèse, à citer dans le rapport).

    python -m scripts.ved_model --ved-dir data/ved --static "data/ved/VED_Static_Data_ICE&HEV.xlsx" --max-files 4
"""
from __future__ import annotations

import argparse
import re
from pathlib import Path

import numpy as np
import pandas as pd
from sklearn.ensemble import HistGradientBoostingRegressor
from sklearn.linear_model import LinearRegression
from sklearn.metrics import mean_absolute_error
from sklearn.model_selection import GroupShuffleSplit

AFR = 14.08            # rapport stœchiométrique E10 utilisé par l'article VED
DENSITE_G_PAR_L = 745  # hypothèse : essence

COLS = {"VehId": "veh", "Trip": "trip", "Timestamp(ms)": "t_ms", "Vehicle Speed[km/h]": "vitesse",
        "MAF[g/sec]": "maf", "Engine RPM[RPM]": "rpm", "OAT[DegC]": "temp_ext", "Fuel Rate[L/hr]": "fuel_rate",
        "Short Term Fuel Trim Bank 1[%]": "stft1", "Short Term Fuel Trim Bank 2[%]": "stft2",
        "Long Term Fuel Trim Bank 1[%]": "ltft1", "Long Term Fuel Trim Bank 2[%]": "ltft2"}


def load(ved_dir: Path, static_path: Path, max_files: int) -> pd.DataFrame:
    static = pd.read_excel(static_path)
    static = static[static["Vehicle Type"] == "ICE"].copy()
    static["cylindree_l"] = static["Engine Configuration & Displacement"].astype(str).str.extract(
        r"(\d+(?:\.\d+)?)\s*L", flags=re.I)[0].astype(float)
    static["poids_lb"] = pd.to_numeric(static["Generalized_Weight"], errors="coerce")
    static = static.rename(columns={"VehId": "veh"})[["veh", "cylindree_l", "poids_lb"]]

    files = sorted(ved_dir.glob("VED_*_week.csv"))[:max_files]
    if not files:
        raise SystemExit(f"Aucun fichier VED_*_week.csv dans {ved_dir}")
    df = pd.concat((pd.read_csv(f, usecols=list(COLS)).rename(columns=COLS) for f in files), ignore_index=True)
    df = df.merge(static, on="veh", how="inner")          # véhicules thermiques seulement

    # carburant (algorithme 1 de l'article, étapes 1 et 2)
    stft = df[["stft1", "stft2"]].mean(axis=1).fillna(0)
    ltft = df[["ltft1", "ltft2"]].mean(axis=1).fillna(0)
    fuel_g_s = df.maf * (1 + stft / 100 + ltft / 100) / AFR
    df["fuel_lh"] = df.fuel_rate.where(df.fuel_rate.notna(), fuel_g_s * 3600 / DENSITE_G_PAR_L)

    # accélération par trajet, à partir de la vitesse et des horodatages
    df = df.sort_values(["veh", "trip", "t_ms"])
    g = df.groupby(["veh", "trip"])
    dt = g.t_ms.diff() / 1000
    df["accel"] = (g.vitesse.diff() / 3.6) / dt
    df["dt_s"] = dt
    df = df[(df.dt_s > 0) & (df.dt_s <= 5)]
    df = df.dropna(subset=["fuel_lh", "vitesse", "rpm", "accel"])
    df = df[(df.fuel_lh >= 0) & (df.fuel_lh < 60) & df.accel.between(-8, 8)]
    print(f"{len(files)} fichiers, {df.veh.nunique()} véhicules thermiques, {len(df):,} lignes exploitables")
    return df


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--ved-dir", type=Path, default=Path("data/ved"))
    ap.add_argument("--static", type=Path, default=Path("data/ved/VED_Static_Data_ICE&HEV.xlsx"))
    ap.add_argument("--max-files", type=int, default=4, help="fichiers hebdomadaires à charger (mémoire)")
    ap.add_argument("--seed", type=int, default=0)
    args = ap.parse_args()

    df = load(args.ved_dir, args.static, args.max_files)
    feats = ["vitesse", "accel", "rpm", "temp_ext", "cylindree_l", "poids_lb"]
    split = GroupShuffleSplit(n_splits=1, test_size=0.2, random_state=args.seed)
    tr, te = next(split.split(df, groups=df.veh))          # découpage par véhicule : aucun véhicule vu
    train, test = df.iloc[tr], df.iloc[te]
    print(f"Train : {train.veh.nunique()} véhicules, test : {test.veh.nunique()} véhicules jamais vus")

    vides = [f for f in feats if train[f].isna().all()]
    if vides:
        print(f"Variables vides dans ces fichiers, écartées : {vides}")
        feats = [f for f in feats if f not in vides]

    base = LinearRegression().fit(train[["vitesse"]], train.fuel_lh)
    model = HistGradientBoostingRegressor(max_iter=300, learning_rate=0.1, random_state=args.seed)
    model.fit(train[feats], train.fuel_lh)

    test = test.assign(pred_base=base.predict(test[["vitesse"]]), pred_gbm=model.predict(test[feats]))
    # erreur par trajet : litres consommés sur le trajet entier, ce qui intéresse un gestionnaire
    test = test.assign(l_reel=test.fuel_lh * test.dt_s / 3600, l_base=test.pred_base * test.dt_s / 3600,
                       l_gbm=test.pred_gbm * test.dt_s / 3600)
    trips = test.groupby(["veh", "trip"])[["l_reel", "l_base", "l_gbm"]].sum()
    trips = trips[trips.l_reel > 0.05]                     # trajets d'au moins 50 mL

    def mape(pred):
        return float(np.median(np.abs(trips[pred] - trips.l_reel) / trips.l_reel))

    print("\n=== Test sur véhicules jamais vus ===")
    print(f"{'Modèle':<28}{'MAE (L/h)':>12}{'Erreur médiane par trajet':>28}")
    print(f"{'Linéaire sur la vitesse':<28}{mean_absolute_error(test.fuel_lh, test.pred_base):>12.2f}{mape('l_base'):>27.1%}")
    print(f"{'Gradient boosting':<28}{mean_absolute_error(test.fuel_lh, test.pred_gbm):>12.2f}{mape('l_gbm'):>27.1%}")
    print(f"\n{len(trips)} trajets de test. Consommation moyenne réelle : {test.fuel_lh.mean():.2f} L/h")


if __name__ == "__main__":
    main()
