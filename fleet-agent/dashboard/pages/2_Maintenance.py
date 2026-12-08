"""Onglet Maintenance (semaine 3) : usure, ordres de travail, actions de la mini GMAO."""
from __future__ import annotations

import sys
from pathlib import Path

import pandas as pd
import psycopg
import streamlit as st

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))  # dossier dashboard/
from fleetdb import DSN, fleet_now, query
from services.maintenance import CAPACITE_ATELIER_JOUR, run_once, transition, wear_table

st.set_page_config(page_title="Fleet Agent : maintenance", layout="wide")
st.title("Maintenance et ordres de travail")

now = fleet_now()
if now is None:
    st.warning("Aucune télémétrie en base.")
    st.stop()

with psycopg.connect(DSN) as conn:
    from psycopg.rows import dict_row
    with conn.cursor(row_factory=dict_row) as cur:
        wear = pd.DataFrame(wear_table(cur, now))

c = st.columns(5)
c[0].metric("En retard (usure ≥ 100 %)", int((wear.etat == "en_retard").sum()))
c[1].metric("À planifier (80 à 100 %)", int((wear.etat == "a_planifier").sum()))
c[2].metric("En entretien", int((wear.statut == "en_entretien").sum()))
c[3].metric("En panne", int((wear.statut == "en_panne").sum()))
c[4].metric("Capacité atelier", f"{CAPACITE_ATELIER_JOUR} / jour")
st.caption(f"Horloge flotte : {now:%Y-%m-%d %H:%M} UTC. Usure = part de l'intervalle consommée depuis le dernier entretien.")

left, right = st.columns([3, 2])
with left:
    st.subheader("Usure par véhicule")
    view = wear.sort_values("usure", ascending=False)[
        ["id", "type", "statut", "usure", "risque_panne", "usage_jour", "jours_restants", "echeance", "depot_id"]]
    st.dataframe(view, hide_index=True, height=520, width="stretch", column_config={
        "id": "Véhicule", "type": "Type", "statut": "Statut", "depot_id": "Dépôt",
        "usure": st.column_config.ProgressColumn("Usure", min_value=0.0, max_value=1.2, format="percent"),
        "risque_panne": st.column_config.ProgressColumn("Risque de panne 24 h", min_value=0.0, max_value=1.0,
                                                        format="percent", help="Modèle prédictif (semaine 6)"),
        "usage_jour": st.column_config.NumberColumn("Usage / jour", format="%.1f",
                                                    help="km par jour (camions), heures par jour (autres)"),
        "jours_restants": st.column_config.NumberColumn("Jours avant 100 %", format="%.0f"),
        "echeance": st.column_config.DateColumn("Échéance estimée"),
    })

with right:
    st.subheader("Ordres de travail ouverts")
    orders = query("""SELECT id, vehicle_id, type, statut, date_prevue, motif FROM maintenance_orders
                      WHERE statut IN ('propose', 'planifie', 'en_cours')
                      ORDER BY CASE statut WHEN 'en_cours' THEN 0 WHEN 'planifie' THEN 1 ELSE 2 END,
                               date_prevue, id""")
    st.dataframe(orders, hide_index=True, height=360, width="stretch", column_config={
        "id": st.column_config.NumberColumn("ID", width="small"), "vehicle_id": "Véhicule",
        "date_prevue": st.column_config.DateColumn("Date prévue")})

    st.markdown("**Actions** : propose → valider → démarrer (immobilise le véhicule) → clôturer (le libère)")
    oid = st.number_input("ID de l'ordre", min_value=1, step=1, value=int(orders.id.iloc[0]) if len(orders) else 1)
    b = st.columns(4)
    action = None
    if b[0].button("Valider", width="stretch"):
        action = "valider"
    if b[1].button("Démarrer", width="stretch"):
        action = "demarrer"
    if b[2].button("Clôturer", type="primary", width="stretch"):
        action = "cloturer"
    if b[3].button("Annuler", width="stretch"):
        action = "annuler"
    if action:
        with psycopg.connect(DSN) as conn:
            msg = transition(conn, int(oid), action)
        (st.success if "effectué" in msg else st.error)(msg)

st.divider()
col1, col2 = st.columns([1, 3])
with col1:
    if st.button("Recalculer maintenant"):
        with psycopg.connect(DSN) as conn:
            st.write(run_once(conn))
with col2:
    st.caption("Le service maintenance recalcule automatiquement toutes les minutes : nouveaux ordres "
               "préventifs dès 80 % d'usure, correctifs sur panne ou alerte critique, planning sous capacité.")

st.subheader("Historique des ordres terminés")
done = query("""SELECT id, vehicle_id, type, motif, date_prevue, cloture_le FROM maintenance_orders
                WHERE statut = 'termine' ORDER BY cloture_le DESC NULLS LAST LIMIT 50""")
st.dataframe(done, hide_index=True, width="stretch")
