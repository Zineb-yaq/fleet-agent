"""Onglet Conducteurs (semaine 4) : score de conduite, événements, surconsommation."""
from __future__ import annotations

import sys
from pathlib import Path

import pandas as pd
import psycopg
import streamlit as st

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))  # dossier dashboard/
from fleetdb import DSN, query
from services.driving import POIDS, compute_scores, save

st.set_page_config(page_title="Fleet Agent : conducteurs", layout="wide")
st.title("Conducteurs : score de conduite")
st.caption("Score sur 100, relatif aux conducteurs du même type de véhicule. Calcul sur les 7 derniers jours simulés.")

df = query("""SELECT d.id, d.nom, d.depot_id, v.id AS vehicule, v.type, d.score_conduite AS score,
                     (d.details_conduite->>'freinages_100km')::float AS freinages_100km,
                     (d.details_conduite->>'accelerations_100km')::float AS accelerations_100km,
                     (d.details_conduite->>'exces_pct')::float AS exces_pct,
                     (d.details_conduite->>'surconso_pct')::float AS surconso_pct,
                     (d.details_conduite->>'ralenti_pct')::float AS ralenti_pct,
                     d.details_conduite->>'indicateurs_du_score' AS indicateurs
              FROM drivers d
              LEFT JOIN LATERAL (SELECT vehicle_id FROM telemetry t WHERE t.driver_id = d.id
                                 ORDER BY ts DESC LIMIT 1) last ON TRUE
              LEFT JOIN vehicles v ON v.id = last.vehicle_id
              ORDER BY d.score_conduite NULLS LAST""")

if df.score.isna().all():
    st.info("Aucun score calculé pour l'instant.")
if st.button("Recalculer les scores"):
    with psycopg.connect(DSN) as conn:
        res = compute_scores(conn)
        if not res.empty:
            save(conn, res)
    st.rerun()

types = ["tous"] + sorted(df.type.dropna().unique().tolist())
choix = st.radio("Type de véhicule", types, horizontal=True)
view = df if choix == "tous" else df[df.type == choix]

c = st.columns(4)
c[0].metric("Conducteurs", len(view))
c[1].metric("Score moyen", f"{view.score.mean():.0f}" if view.score.notna().any() else "n/d")
c[2].metric("Sous 40 / 100", int((view.score < 40).sum()))
c[3].metric("Surconsommation médiane", f"{view.surconso_pct.median():+.1%}" if view.surconso_pct.notna().any() else "n/d")

st.dataframe(view, hide_index=True, width="stretch", height=520, column_config={
    "id": "ID", "nom": "Nom", "depot_id": "Dépôt", "vehicule": "Véhicule", "type": "Type",
    "score": st.column_config.ProgressColumn("Score", min_value=0, max_value=100, format="%.0f"),
    "freinages_100km": st.column_config.NumberColumn("Freinages / 100 km", format="%.1f"),
    "accelerations_100km": st.column_config.NumberColumn("Accélérations / 100 km", format="%.1f"),
    "exces_pct": st.column_config.NumberColumn("Temps en excès de vitesse", format="percent"),
    "surconso_pct": st.column_config.NumberColumn("Surconsommation", format="percent"),
    "ralenti_pct": st.column_config.NumberColumn("Ralenti moteur (hors score)", format="percent"),
    "indicateurs": "Indicateurs utilisés",
})

st.subheader("Méthode")
st.markdown(
    "Chaque indicateur devient un rang centile parmi les conducteurs du même type, puis une moyenne pondérée : "
    + ", ".join(f"{k} {v:.0%}" for k, v in POIDS.items())
    + ". Un indicateur qui ne varie pas dans un type (par exemple les freinages brusques des chariots, "
      "qui roulent sous 20 km/h) est ignoré pour ce type. La surconsommation compare la consommation réelle "
      "à celle prédite par un modèle entraîné sur les autres véhicules du même type."
)
