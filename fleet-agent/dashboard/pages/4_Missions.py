"""Onglet Missions (semaine 5) : générer, proposer (CP-SAT contre glouton), valider."""
from __future__ import annotations

import sys
from datetime import timedelta
from pathlib import Path

import pandas as pd
import psycopg
import streamlit as st

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))  # dossier dashboard/
from fleetdb import DSN, fleet_now, query
from services.assignment import evaluate, load_problem, save_proposal, solve_cpsat, solve_greedy, validate_proposal, verify

st.set_page_config(page_title="Fleet Agent : missions", layout="wide")
st.title("Missions et affectation")

now = fleet_now()
if now is None:
    st.warning("Aucune télémétrie en base.")
    st.stop()

c1, c2, c3 = st.columns([2, 1, 1])
day = c1.date_input("Jour des missions", value=(now + timedelta(days=1)).date())
n = c2.number_input("Missions à générer", 5, 100, 30, step=5)
if c3.button("Générer", width="stretch"):
    from scripts.generate_missions import make_missions
    seed = int(query("SELECT count(*) AS n FROM missions").n[0])
    with psycopg.connect(DSN) as conn, conn.cursor() as cur:
        for m in make_missions(day, int(n), seed):
            cur.execute("""INSERT INTO missions (origine, destination, debut_prevu, charge_kg, type_vehicule_requis,
                                                 duree_min, depot_id)
                           VALUES (ST_MakePoint(%s, %s)::geography, ST_MakePoint(%s, %s)::geography, %s, %s, %s, %s, %s)""",
                        (m.origine[1], m.origine[0], m.destination[1], m.destination[0], m.debut, m.charge_kg, m.type,
                         m.duree_min, m.depot_id))
    st.success(f"{n} missions créées pour le {day}.")

st.subheader("Proposition d'affectation")
st.caption("L'optimiseur propose, le gestionnaire valide (BF10). Rien n'est envoyé aux véhicules avant validation.")
b1, b2 = st.columns(2)
if b1.button("Calculer la proposition", type="primary", width="stretch"):
    with psycopg.connect(DSN) as conn:
        vehicles, missions = load_problem(conn, day)
        if not missions:
            st.warning("Aucune mission à affecter ce jour-là.")
        else:
            sol, info = solve_cpsat(vehicles, missions)
            greedy = solve_greedy(vehicles, missions)
            save_proposal(conn, vehicles, missions, sol)
            ec, eg = evaluate(vehicles, missions, sol), evaluate(vehicles, missions, greedy)
            st.session_state["comparaison"] = pd.DataFrame(
                [{"méthode": "CP-SAT", **ec, "contraintes violées": len(verify(vehicles, missions, sol))},
                 {"méthode": "Glouton (baseline)", **eg, "contraintes violées": len(verify(vehicles, missions, greedy))}])
            st.session_state["info"] = info
if b2.button("Valider la proposition", width="stretch"):
    with psycopg.connect(DSN) as conn:
        k = validate_proposal(conn, day)
    st.success(f"{k} affectations validées. Le dispatch enverra chaque mission à son heure de début.")

if "comparaison" in st.session_state:
    st.dataframe(st.session_state["comparaison"], hide_index=True, width="stretch")
    st.caption(f"Solveur : {st.session_state['info']}")

missions = query("""SELECT m.id, m.type_vehicule_requis AS type, m.debut_prevu, m.duree_min, m.charge_kg, m.depot_id,
                           m.statut, a.vehicle_id, a.driver_id, a.score AS km_a_vide,
                           (a.valide_le IS NOT NULL) AS validee
                    FROM missions m LEFT JOIN assignments a ON a.mission_id = m.id
                    WHERE m.debut_prevu::date = %s ORDER BY m.debut_prevu""", (day,))
k = st.columns(4)
k[0].metric("Missions du jour", len(missions))
k[1].metric("Avec véhicule proposé", int(missions.vehicle_id.notna().sum()))
k[2].metric("Validées", int(missions.validee.fillna(False).sum()))
k[3].metric("En cours ou terminées", int(missions.statut.isin(["en_cours", "terminee"]).sum()))
st.dataframe(missions, hide_index=True, width="stretch", height=480, column_config={
    "debut_prevu": st.column_config.DatetimeColumn("Début (UTC)", format="HH:mm"),
    "duree_min": "Durée (min)", "charge_kg": "Charge (kg)", "vehicle_id": "Véhicule", "driver_id": "Conducteur",
    "km_a_vide": st.column_config.NumberColumn("Km à vide", format="%.1f")})
